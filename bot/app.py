"""The Discord client: builds the command tree and syncs it on startup."""
import logging

import discord
from discord import app_commands
from discord.ext import tasks

from bot.fflogs import FFLogsClient

from .commands import register
from .config import ROOT
from .db import DB
from .grid import GridConfig
from .posting import post_rating_prompts
from .openings import open_scheduled
from .run_edit import close_finished, send_cancel_notices
from .announce_card import AnnounceButton, refresh_due_cards
from .grid_card import refresh_live_grids
from .reminders import send_due_reminders, watch_fflogs
from .draft_view import DraftButton
from .shortage import check_due
from .trust_records import record_started
from .solver_run import SolverButton, ask, recover, remind_drafts, run_due as run_solver
from .prog_queue import backfill, purge_cache, queue_refreshes, run_jobs, watch_prog_points
from .snapshots import take_due_snapshots
from .panel import PanelButton
from .views import RatePartyButton
from .fflogs_test import LookNowButton, TestCancelButton, TestDoneButton
from .parties import auto_end_parties
from .party_views import (PartyEditButton, PartyEndedButton, PartyFinishedButton, PartyHelpButton, PartyPfButton, PartyStartedButton,
                          WhySwappedButton)
from .confirm_views import CancelButton, ConfirmButton
from .fflogs_views import (FFLogsCorrectButton, FFLogsLinkButton, FFLogsNoButton, FFLogsWrongButton,
                           FFLogsYesButton)
from .confirmations import send_confirmation_reminders
from .threads_cleanup import cleanup_threads
from .retries import run_due
from .services import Ctx
from .lodestone import LodestoneClient

log = logging.getLogger("raidbot")


def build_ctx(cfg):
    url = cfg["database_url"]
    if not url:
        raise SystemExit("Set DATABASE_URL in .env, like postgresql://user:password@host:5432/raidbot "
                         "(the dashboard migrates that database; see the README).")
    fflogs = (FFLogsClient(cfg["fflogs_client_id"], cfg["fflogs_client_secret"])
        if cfg.get("fflogs_client_id") and cfg.get("fflogs_client_secret") else None)
    ctx = Ctx(db=DB(url, ROOT / cfg.get("prog_points_dir", "prog_points")), cfg=cfg, grid=GridConfig.from_config(cfg),
        lodestone=LodestoneClient(cfg["lodestone_region"]), fflogs=fflogs)
    if fflogs is not None:                          # remember when FFLogs stops answering (see reminders.watch_fflogs)
        fflogs.monitor = lambda ok, error: ctx.db.record_service("fflogs", ok, ctx.now(), error)
    from .lyrics import Lyrics
    if Lyrics.available():                          # announcement lyrics (luneby); without it they are just left out
        ctx.lyrics = Lyrics(str(ROOT / cfg.get("lyrics_cache", "data/luneby.db")))
    else:
        log.info("luneby is not installed: announcements have no lyrics")
    return ctx


class RaidBot(discord.Client):
    def __init__(self, ctx, guild_id=None):
        intents = discord.Intents.default()                      # slash commands need no privileged intents
        intents.members = bool(ctx.cfg.get("members_intent"))    # opt-in: lets the bot read who holds the helper role
        super().__init__(intents=intents)
        self.ctx, self.guild_id = ctx, guild_id
        ctx.get_channel = self._get_channel
        ctx.in_guild = self._in_guild
        ctx.send_dm = self._send_dm
        ctx.role_members = self._role_members if intents.members else None
        self.tree = app_commands.CommandTree(self)
        register(self.tree, ctx)
        self.tree.on_error = self.on_tree_error

    async def load_emojis(self):
        """The application's emojis (developer portal → Emojis), by name: role icons in /run hub. Missing ones
        fall back to text, so a failure here is only logged."""
        try:
            fetch = getattr(self, "fetch_application_emojis", None)       # discord.py 2.5+
            self.ctx.emojis = {e.name: str(e) for e in await fetch()} if fetch else {}
        except Exception:
            log.exception("could not load the application emojis; roles are shown as text")

    async def setup_hook(self):
        if self.guild_id:                                         # instant, one server
            guild = discord.Object(id=int(self.guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:                                                     # global, can take up to an hour to appear
            await self.tree.sync()
        await self.load_emojis()
        cfg = self.ctx.cfg
        if cfg.get("home_guild_id") is None and any(cfg.get(k) for k in ("organizer_role_id", "reminder_channel_id",
                                                                         "parties_channel_id")):
            log.warning("ORGANIZER_ROLE_ID / REMINDER_CHANNEL_ID / PARTIES_CHANNEL_ID are set but GUILD_ID is not, so "
                        "they belong to no server and are ignored. Set GUILD_ID (your home server) or configure "
                        "each server with /settings.")
        self.add_dynamic_items(DraftButton, AnnounceButton, RatePartyButton, PartyEndedButton, PartyHelpButton, PartyEditButton, PartyPfButton, TestDoneButton, TestCancelButton, LookNowButton, WhySwappedButton,
                               PartyStartedButton, PartyFinishedButton,
                               FFLogsCorrectButton, FFLogsWrongButton, FFLogsLinkButton, FFLogsYesButton,
                               FFLogsNoButton,
                               ConfirmButton, CancelButton, PanelButton, SolverButton)           # the thread buttons keep working after a restart
        try:                                                      # decides when the solver runs (solver_run.py)
            app = await self.application_info()
            self.ctx.owner_id = app.team.owner_id if app.team else app.owner.id
        except Exception:
            log.exception("could not look up the bot's owner; set SOLVER_USER_ID to let the bot run the solver")
        recover(self.ctx)
        self.reminder_loop.start()
        self.prog_loop.start()
        self.solver_loop.start()
        self._lyrics_task = self.loop.create_task(self._register_lyrics())   # keep a reference: tasks are weakly held
        self._panel_task = self.loop.create_task(self._refresh_panels())

    async def _register_lyrics(self):
        """Refill luneby's cache with every server's lyrics source (in the background: it may take a while)."""
        from .lyrics import register_all
        try:
            n = await register_all(self.ctx)
            if n:
                log.info("lyrics ready for %d server(s)", n)
        except Exception:
            log.exception("registering the lyrics sources failed")

    async def _refresh_panels(self):
        """Posted player panels get the current text and buttons (once the bot can reach Discord)."""
        from .panel import refresh_panels
        await self.wait_until_ready()
        try:
            n = await refresh_panels(self.ctx)
            if n:
                log.info("updated %d player panel(s)", n)
        except Exception:
            log.exception("updating the player panels failed")

    async def close(self):
        if self.ctx.lyrics is not None:
            try:
                await self.ctx.lyrics.close()
            except Exception:
                log.warning("closing luneby failed", exc_info=True)
        await super().close()

    def _role_members(self, guild_id, role_id):
        guild = self.get_guild(int(guild_id))
        role = guild.get_role(int(role_id)) if guild else None
        return [m.id for m in role.members] if role else None

    async def _send_dm(self, user_id, text, view=None):
        user = self.get_user(int(user_id)) or await self.fetch_user(int(user_id))
        await user.send(text, **({"view": view} if view is not None else {}))

    def _in_guild(self, guild_id):
        """Is the bot in this server? Until it has its server list (still starting), assume it is."""
        return not self.is_ready() or self.get_guild(int(guild_id)) is not None

    async def _get_channel(self, channel_id):
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

    @tasks.loop(minutes=1)
    async def reminder_loop(self):
        """Once a minute: freeze signups of days that just closed, then nag organizers about days not yet exported.

        Solving is solver_loop's: here the host is only asked about it."""
        try:
            take_due_snapshots(self.ctx.db, self.ctx.now(), self.ctx.cfg)     # freeze each day's signups at its cutoff
        except Exception:
            log.exception("taking day snapshots failed")
        try:
            record_started(self.ctx)                                             # before the party can end or be looked up
        except Exception:
            log.exception("recording started parties failed")
        try:
            await auto_end_parties(self.ctx)                                     # slots that ran out of time
        except Exception:
            log.exception("auto-ending parties failed")
        try:
            from .fflogs_test import auto_end
            await auto_end(self.ctx)                                             # /fflogs tests nobody ended
        except Exception:
            log.exception("auto-ending FFLogs tests failed")
        try:
            await post_rating_prompts(self.ctx)                                  # slots that just ended
        except Exception:
            log.exception("posting rating prompts failed")
        try:
            await send_confirmation_reminders(self.ctx)                          # unconfirmed players, slot starting soon
        except Exception:
            log.exception("confirmation reminders failed")
        try:
            await cleanup_threads(self.ctx)                                      # party threads N days after the end
        except Exception:
            log.exception("thread cleanup failed")
        try:
            await run_due(self.ctx)                                              # actions waiting on a permission
        except Exception:
            log.exception("retrying Discord actions failed")
        try:
            await close_finished(self.ctx)                                       # events whose last slot ended
        except Exception:
            log.exception("closing finished events failed")
        try:
            await send_cancel_notices(self.ctx)                                  # cancels that can't be undone any more
        except Exception:
            log.exception("cancel notices failed")
        try:
            await refresh_due_cards(self.ctx)                                    # announcements whose state changed by time
        except Exception:
            log.exception("updating announcements failed")
        try:
            await refresh_live_grids(self.ctx)                                   # availability events' live grid cards
        except Exception:
            log.exception("updating live grids failed")
        try:
            await open_scheduled(self.ctx)                                       # events whose open_at has passed
        except Exception:
            log.exception("scheduled opening failed")
        try:
            await watch_fflogs(self.ctx, self._get_channel)                      # tell organizers if FFLogs is down
        except Exception:
            log.exception("FFLogs watch failed")
        for step in (queue_refreshes,                                            # scheduled refresh (off unless prog_refresh_days > 0)
                     watch_prog_points,                                          # prog points edited: recheck signed-up players
                     purge_cache):                                               # characters unlinked for 30 days
            try:
                step(self.ctx)
            except Exception:
                log.exception("prog map upkeep (%s) failed", step.__name__)
        try:
            await ask(self.ctx)                                                  # before the reminders, which skip its days
            await remind_drafts(self.ctx)                                        # solved, but nobody approved it
        except Exception:
            log.exception("asking about the solver failed")
        try:
            await send_due_reminders(self.ctx, self._get_channel)
        except Exception:
            log.exception("reminder check failed")       # keep the loop alive

    @tasks.loop(minutes=1)
    async def prog_loop(self):
        """Once a minute: the next FFLogs lookups (new characters, parties that ended). Its own loop, so a slow
        FFLogs never delays the reminders."""
        try:
            await run_jobs(self.ctx)
        except Exception:
            log.exception("FFLogs jobs failed")

    @tasks.loop(minutes=1)
    async def solver_loop(self):
        """Once a minute: days whose time to be solved has come. Its own loop, a solve can take minutes."""
        try:
            await run_solver(self.ctx)
        except Exception:
            log.exception("running the solver failed")
        try:
            await check_due(self.ctx)                                            # closing soon: who is missing?
        except Exception:
            log.exception("looking for missing players failed")

    @solver_loop.before_loop
    async def _before_solver(self):
        await self.wait_until_ready()

    @prog_loop.before_loop
    async def _before_prog(self):
        await self.wait_until_ready()
        try:
            n = backfill(self.ctx)
            if n:
                log.info("queued FFLogs lookups for %d character(s) without a score", n)
        except Exception:
            log.exception("queueing FFLogs lookups failed")

    @reminder_loop.before_loop
    async def _before_reminders(self):
        await self.wait_until_ready()

    async def on_ready(self):
        # sync commands
        # self.tree.clear_commands(guild=None)
        # await self.tree.sync()
        log.info("Logged in as %s", self.user)

    async def on_tree_error(self, interaction, error):
        log.exception("command failed", exc_info=error)
        msg = "Something went wrong. The organizers can check the bot log."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception as e:                     # expired interaction (10062) or Discord unreachable: nothing to tell
            log.warning("could not tell the user the command failed: %s", e)
