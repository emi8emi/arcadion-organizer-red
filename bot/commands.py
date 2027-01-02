"""Slash command registration. Thin wrappers: the real logic is in handlers.py."""
import os
from typing import Optional

import discord
from discord import app_commands
from zoneinfo import available_timezones

from . import character_handlers, handlers, helper_panel, hub, run_edit, solver_run, trust_handlers
from .config import ROLES, role_label


# 1. Cache the sorted list of timezones globally at startup 
# This avoids scanning 600 timezones on every single keystroke
ALL_TIMEZONES = sorted(tz for tz in available_timezones() if tz == "UTC" or "/" in tz)   # no legacy names like EST

# 2. Define the autocomplete callback function
async def timezone_autocomplete(
    interaction: discord.Interaction, 
    current: str
) -> list[app_commands.Choice[str]]:
    """Filters timezones on the fly based on user input (max 25 results)."""
    cleaned_input = current.strip().lower()
    
    # Filter the cached list to find partial matches
    matches = [
        tz for tz in ALL_TIMEZONES 
        if cleaned_input in tz.lower()
    ]
    
    # Discord cuts off autocomplete arrays at exactly 25 items
    return [
        app_commands.Choice(name=tz, value=tz)
        for tz in matches[:25]
    ]



class RunGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="run", description="Organizers: manage signup runs", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="create", description="Create an event: a guided form, or upload an event JSON file")
    @app_commands.describe(spec="Optional: an event JSON file (see /run spec) instead of the form")
    async def create(self, interaction: discord.Interaction, spec: Optional[discord.Attachment] = None):
        await handlers.run_create(self.ctx, interaction, spec)

    @app_commands.command(name="spec", description="Get an event's JSON spec as a file (to copy it or edit it)")
    @app_commands.describe(name="Run name (default: the newest run)")
    async def spec(self, interaction: discord.Interaction, name: Optional[str] = None):
        await handlers.run_spec(self.ctx, interaction, name)

    @app_commands.command(name="edit", description="Open or close an event or a day, change closing times, rename it")
    @app_commands.describe(name="Run name (default: the newest run, or a picker when several are live)")
    async def edit(self, interaction: discord.Interaction, name: Optional[str] = None):
        await run_edit.start(self.ctx, interaction, name)

    @app_commands.command(name="hub", description="One panel for an event: signups, parties, next steps and the other panels")
    @app_commands.describe(name="Run name (default: the newest run, or a picker when several are live)")
    async def hub(self, interaction: discord.Interaction, name: Optional[str] = None):
        await hub.start(self.ctx, interaction, name)

    @app_commands.command(name="status", description="Live signup heatmap: ticks per slot, split by role")
    @app_commands.describe(name="Run name (default: the newest run)", day="Optional: only this day, as YYYY-MM-DD, like 2026-12-31")
    async def status(self, interaction: discord.Interaction, name: Optional[str] = None,
                     day: Optional[str] = None):
        await handlers.run_status(self.ctx, interaction, name, day)


class DraftGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="draft", description="Organizers: solver hand-off", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="export", description="Export one day's signups as solver input (JSON file)")
    @app_commands.describe(name="Run name (default: the newest run)",
                           day="The day as YYYY-MM-DD, like 2026-12-31 (default: the earliest closed day not exported yet)",
                           force="Export a day whose signups are still open (the draft goes stale if anything changes)")
    async def export(self, interaction: discord.Interaction, name: Optional[str] = None,
                     day: Optional[str] = None, force: bool = False):
        await handlers.draft_export(self.ctx, interaction, name, day, force)

    @app_commands.command(name="import", description="Import a solver draft for one day (refused if signups changed)")
    @app_commands.describe(draft_file="The draft.json the solver wrote", name="Run name (default: the newest run)",
                           day="The day as YYYY-MM-DD, like 2026-12-31 (default: found from the draft's fingerprint)")
    async def import_(self, interaction: discord.Interaction, draft_file: discord.Attachment,
                      name: Optional[str] = None, day: Optional[str] = None):
        await handlers.draft_import(self.ctx, interaction, draft_file, name, day)


    @app_commands.command(name="view", description="Look at one day's draft: parties, prog, and who has no party")
    @app_commands.describe(name="Run name (default: the newest run)",
                           day="The day as YYYY-MM-DD, like 2026-12-31 (default: the earliest day with a draft)")
    async def view(self, interaction: discord.Interaction, name: Optional[str] = None, day: Optional[str] = None):
        await handlers.draft_view(self.ctx, interaction, name, day)

    @app_commands.command(name="approve", description="Confirm one day's draft and post the parties in the parties channel")
    @app_commands.describe(name="Run name (default: the newest run)",
                           day="The day as YYYY-MM-DD, like 2026-12-31 (default: the earliest day with a draft)")
    async def approve(self, interaction: discord.Interaction, name: Optional[str] = None, day: Optional[str] = None):
        await handlers.draft_approve(self.ctx, interaction, name, day)

    @app_commands.command(name="confirm", description="Ask the draft's players to confirm (one message per slot, pings them)")
    @app_commands.describe(name="Run name (default: the newest run)",
                           day="The day as YYYY-MM-DD, like 2026-12-31 (default: the earliest day with a draft)")
    async def confirm(self, interaction: discord.Interaction, name: Optional[str] = None, day: Optional[str] = None):
        await handlers.draft_confirm(self.ctx, interaction, name, day)


class PartyGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="party", description="Organizers: edit approved parties", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="import", description="Apply an edited party JSON (from the Edit composition panel)")
    @app_commands.describe(party_file="The party-N.json you exported and edited")
    async def import_(self, interaction: discord.Interaction, party_file: discord.Attachment):
        await handlers.party_import(self.ctx, interaction, party_file)

    @app_commands.command(name="dashboard", description="Which parties and threads need attention (confirmations, threads)")
    @app_commands.describe(name="Run name (default: the newest run)", day="The day as YYYY-MM-DD, like 2026-12-31 (default: first day needing attention)")
    async def dashboard(self, interaction: discord.Interaction, name: Optional[str] = None, day: Optional[str] = None):
        await handlers.party_dashboard(self.ctx, interaction, name, day)


class FFLogsGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="fflogs", description="FFLogs checks", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="test", description="Test the FFLogs check on a party you're playing with now (PF too)")
    async def test(self, interaction: discord.Interaction):
        from . import fflogs_test
        await fflogs_test.start(self.ctx, interaction)


class VotesGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="votes", description="Organizers: ratings between players", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="summary", description="Older per-player likes and dislikes received (no voter names)")
    async def summary(self, interaction: discord.Interaction):
        await handlers.votes_summary(self.ctx, interaction)


class FeedbackGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="feedback", description="Organizers: reports of who fell short of a party's expectations", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="summary", description="Who fell short of a party's expectations, per player (no reporter names)")
    async def summary(self, interaction: discord.Interaction):
        await handlers.feedback_summary(self.ctx, interaction)

    @app_commands.command(name="player", description="Read the reports (leave empty for everyone) and dismiss misuse")
    @app_commands.describe(player="Only reports about this player")
    async def player(self, interaction: discord.Interaction, player: Optional[discord.Member] = None):
        await handlers.feedback_player(self.ctx, interaction, player)



    @app_commands.command(name="prog", description="Organizers: a player's selected, reached (FFLogs) and expected prog")
    @app_commands.describe(member="Whose prog", content="The fight (optional while there is only one)")
    async def prog(self, interaction: discord.Interaction, member: discord.Member, content: Optional[str] = None):
        await handlers.prog_check(self.ctx, interaction, member, content)


class DebugGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="debug", description="Organizers: testing helpers", guild_only=True)
        self.ctx = ctx

    @app_commands.command(name="delete_event", description="Testing: delete an event for good (organizers cancel instead)")
    @app_commands.describe(name="Run name")
    async def delete_event(self, interaction: discord.Interaction, name: str):
        await run_edit.debug_delete(self.ctx, interaction, name)

    @app_commands.command(name="complete", description="Testing: mark approved slots as ended so voting can start")
    @app_commands.describe(name="Run name (default: the newest run)",
                           day="Optional: only this day, as YYYY-MM-DD, like 2026-12-31 (default: every day of the run)")
    async def complete(self, interaction: discord.Interaction, name: Optional[str] = None,
                       day: Optional[str] = None):
        await handlers.debug_complete(self.ctx, interaction, name, day)

    @app_commands.command(name="parties", description="Testing: approved parties on a day with this member in each")
    @app_commands.describe(member="The real player put in every party", day="Day as YYYY-MM-DD, like 2026-12-31",
                           count="How many parties (one per slot, from `time` on)", role="Their seat (default: their first role)",
                           time="First slot, like 20:00 (default: the day's first slot)", name="Run name (default: the newest run)",
                           target="Target checkpoint number (default 0)")
    @app_commands.choices(role=[app_commands.Choice(name=role_label(r), value=r) for r in ROLES])
    async def parties(self, interaction: discord.Interaction, member: discord.Member, day: str,
                      count: app_commands.Range[int, 1, 10] = 1, role: Optional[app_commands.Choice[str]] = None,
                      time: Optional[str] = None, name: Optional[str] = None, target: int = 0):
        await handlers.debug_parties(self.ctx, interaction, member, day, count, role.value if role else None, time,
                                     name, target)

    @app_commands.command(name="clear_day", description="Testing: delete every party of a day with its threads")
    @app_commands.describe(day="Day as YYYY-MM-DD, like 2026-12-31", name="Run name (default: the newest run)")
    async def clear_day(self, interaction: discord.Interaction, day: str, name: Optional[str] = None):
        await handlers.debug_clear_day(self.ctx, interaction, day, name)

    @app_commands.command(name="cleanup", description="Testing: delete ended parties' threads now (no waiting days)")
    @app_commands.describe(day="Optional: only this day, as YYYY-MM-DD, like 2026-12-31", name="Run name (default: the newest run)")
    async def cleanup(self, interaction: discord.Interaction, day: Optional[str] = None, name: Optional[str] = None):
        await handlers.debug_cleanup(self.ctx, interaction, day, name)

    @app_commands.command(name="setprog", description="Testing: set a player's current prog point")
    @app_commands.describe(member="Whose prog", checkpoint="Checkpoint number (see /availability for the list)",
                           content="The fight (optional while there is only one)")
    async def setprog(self, interaction: discord.Interaction, member: discord.Member, checkpoint: int,
                      content: Optional[str] = None):
        await handlers.debug_setprog(self.ctx, interaction, member, checkpoint, content)

    @app_commands.command(name="score", description="Testing: score a player's FFLogs and store the highest prog they reached")
    @app_commands.describe(member="Whose logs",
                           count="Most reports to read (default 10)",
                           hours="Only reports from the last N hours (default 48, 0 = no limit)",
                           character="Which character, if they have several",
                           reset="Throw away stored scores and start over",
                           content="The fight (optional while there is only one)")
    async def score(self, interaction: discord.Interaction, member: discord.Member,
                    count: int = 10, character: Optional[str] = None,
                    reset: bool = False, content: Optional[str] = None,
                    hours: Optional[int] = None):
        await handlers.debug_score(self.ctx, interaction, member, count, character, reset, content, hours)

    @app_commands.command(name="recheck", description="Testing: queue FFLogs rechecks of stale prog, and say why or why not")
    @app_commands.describe(member="One player (leave empty: everyone signed up to an open run)",
                           content="The fight (optional while there is only one)")
    async def recheck(self, interaction: discord.Interaction, member: Optional[discord.Member] = None,
                      content: Optional[str] = None):
        await handlers.debug_recheck(self.ctx, interaction, member, content)

    @app_commands.command(name="apicost", description="Testing: what registering this character costs in FFLogs API points")
    @app_commands.describe(name="Character name", world="Their world (server)")
    async def apicost(self, interaction: discord.Interaction, name: str, world: str):
        await handlers.debug_apicost(self.ctx, interaction, name, world)

    @app_commands.command(name="apilist", description="Testing: FFLogs API points to list a character's newest reports with their pulls")
    @app_commands.describe(name="Character name", world="Their world (server)",
                           sizes="How many newest reports to list, up to four numbers (default 30,60,90)")
    async def apilist(self, interaction: discord.Interaction, name: str, world: str, sizes: str = "30,60,90"):
        await handlers.debug_apilist(self.ctx, interaction, name, world, sizes)

    @app_commands.command(name="sync_checkpoints", description="Testing: re-read the fight's prog point file now")
    @app_commands.describe(content="The fight (optional while there is only one)")
    async def sync_checkpoints(self, interaction: discord.Interaction, content: Optional[str] = None):
        await handlers.debug_sync_checkpoints(self.ctx, interaction, content)


class SettingsGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="settings", description="Server settings: organizer role, channels, thread cleanup",
                         guild_only=True, default_permissions=discord.Permissions(manage_guild=True))
        self.ctx = ctx

    @app_commands.command(name="show", description="Show this server's settings")
    async def show(self, interaction: discord.Interaction):
        await handlers.settings_show(self.ctx, interaction)

    @app_commands.command(name="set", description="Set the organizer role and/or channels (leave out what you keep)")
    @app_commands.describe(organizer_role="Role that counts as organizer (Manage Server always counts)",
                           reminder_channel="Channel where I remind organizers to run /draft export",
                           parties_channel="Channel where I create the party threads after /draft approve",
                           user_panel_channel="Channel where I post and pin the player panel (availability, characters)",
                           thread_cleanup_days="Delete a party's thread this many days after the party ends (0 = never)",
                           lyrics="Lyric lines for event announcements: a Spotify/YouTube playlist URL or an artist name",
                           timezone="Times for players who haven't set their own, like Europe/London (default New York)")
    @app_commands.autocomplete(timezone=timezone_autocomplete)
    async def set(self, interaction: discord.Interaction, organizer_role: Optional[discord.Role] = None,
                  reminder_channel: Optional[discord.TextChannel] = None,
                  parties_channel: Optional[discord.TextChannel] = None,
                  user_panel_channel: Optional[discord.TextChannel] = None,
                  thread_cleanup_days: Optional[app_commands.Range[int, 0, 60]] = None,
                  lyrics: Optional[app_commands.Range[str, 1, 300]] = None,
                  timezone: Optional[str] = None):
        await handlers.settings_set(self.ctx, interaction, organizer_role, reminder_channel, parties_channel,
                                    user_panel_channel, thread_cleanup_days, lyrics, timezone)

    @app_commands.command(name="retry", description="Try again now what failed because I was missing a permission")
    async def retry(self, interaction: discord.Interaction):
        await handlers.settings_retry(self.ctx, interaction)

    @app_commands.command(name="clear", description="Remove one setting, so the bot's default applies again")
    @app_commands.choices(setting=[app_commands.Choice(name="Organizer role", value="organizer_role_id"),
                                   app_commands.Choice(name="Reminder channel", value="reminder_channel_id"),
                                   app_commands.Choice(name="Parties channel", value="parties_channel_id"),
                                   app_commands.Choice(name="User panel channel", value="user_panel_channel_id"),
                                   app_commands.Choice(name="Thread cleanup days", value="thread_cleanup_days"),
                                   app_commands.Choice(name="Announcement lyrics", value="lyrics_source"),
                                   app_commands.Choice(name="Timezone", value="timezone")])
    async def clear(self, interaction: discord.Interaction, setting: app_commands.Choice[str]):
        await handlers.settings_clear(self.ctx, interaction, setting.value)

async def my_character_autocomplete(interaction: discord.Interaction, current: str):
    """The player's own verified characters (value = the character's row id)."""
    rows = character_handlers.character_choices(interaction.client.ctx, interaction.user.id)
    return [app_commands.Choice(name=label[:100], value=cid) for label, cid in rows
            if current.lower() in label.lower()][:25]


class CharacterGroup(app_commands.Group):
    def __init__(self, ctx):
        super().__init__(name="character", description="Your FFXIV characters", guild_only=True)
        self.ctx = ctx

    @app_commands.command(description="Add a character: I give you a code to put in your Lodestone profile")
    @app_commands.describe(name="Character name, like Y'shtola Rhul", world="World, like Exodus")
    async def add(self, interaction: discord.Interaction, name: str, world: str):
        await character_handlers.character_add(self.ctx, interaction, name, world)

    @app_commands.command(description="Check your Lodestone profile for the code and finish adding the character")
    async def verify(self, interaction: discord.Interaction):
        await character_handlers.character_verify(self.ctx, interaction)

    @app_commands.command(name="list", description="Your verified characters")
    async def list_(self, interaction: discord.Interaction):
        await character_handlers.character_list(self.ctx, interaction)

    @app_commands.command(description="Remove one of your characters")
    @app_commands.autocomplete(character=my_character_autocomplete)
    @app_commands.describe(character="The character to remove")
    async def remove(self, interaction: discord.Interaction, character: int):
        await character_handlers.character_remove(self.ctx, interaction, character)


def register(tree, ctx):
    tree.add_command(RunGroup(ctx))
    tree.add_command(DraftGroup(ctx))
    @tree.command(name="helper", description="Organizers: who helps with which fight, who they support, and players who need support")
    @app_commands.guild_only()
    @app_commands.describe(content="Show only this fight's helpers (optional)")
    async def helper(interaction: discord.Interaction, content: Optional[str] = None):
        await helper_panel.start(ctx, interaction, content)

    @tree.command(name="trust", description="Organizers: a player's prog trust per fight, or override it")
    @app_commands.guild_only()
    @app_commands.describe(player="The player", content="The fight (optional: all fights when showing)",
                           level="Override: high or low; auto goes back to their track record")
    @app_commands.choices(level=[app_commands.Choice(name="High", value="high"),
                                 app_commands.Choice(name="Low", value="low"),
                                 app_commands.Choice(name="Auto (track record)", value="auto")])
    async def trust_cmd(interaction: discord.Interaction, player: discord.Member, content: Optional[str] = None,
                        level: Optional[str] = None):
        await trust_handlers.trust_command(ctx, interaction, player, content, level)

    tree.add_command(PartyGroup(ctx))
    if ctx.cfg.get("fflogs_test_command"):   # off by default; buttons on tests already posted work either way
        tree.add_command(FFLogsGroup(ctx))
    tree.add_command(VotesGroup(ctx))
    tree.add_command(FeedbackGroup(ctx))
    tree.add_command(SettingsGroup(ctx))
    tree.add_command(CharacterGroup(ctx))
    if os.getenv("DEBUG_COMMANDS") == "1":  # testing only, off by default
        tree.add_command(DebugGroup(ctx))

    @tree.command(name="solver", description="The bot's host: when the solver runs")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(mode="When a day's signups close", wait="Request: run it after this many minutes without an answer")
    @app_commands.choices(mode=[app_commands.Choice(name="Auto: run it right away", value="auto"),
                                app_commands.Choice(name="Request: ask me first, run if I don't answer", value="request"),
                                app_commands.Choice(name="Manual: never start by itself", value="manual")])
    async def solver_cmd(interaction: discord.Interaction, mode: Optional[str] = None,
                         wait: Optional[app_commands.Range[int, 5, 720]] = None):
        await solver_run.command(ctx, interaction, mode, wait)

    @tree.command(name="rate", description="Say whether your finished party met your expectations (private)")
    @app_commands.guild_only()
    async def rate(interaction: discord.Interaction):
        await handlers.rate(ctx, interaction)

    @tree.command(name="availability", description="Sign up: your roles, prog and the slots you can play")
    @app_commands.describe(timezone="Your timezone, like Europe/London: slot times show in it from now on")
    @app_commands.autocomplete(timezone=timezone_autocomplete)    # filters a fixed list in memory: no API calls
    @app_commands.guild_only()
    async def availability(interaction: discord.Interaction, timezone: Optional[str] = None):
        await handlers.availability(ctx, interaction, timezone)

    @tree.command(name="limits", description="See or change your limits for the open run")
    @app_commands.describe(max_per_day="Most parties you want per day", max_per_run="Most parties for the whole run",
                           drop_checkpoints="Checkpoints below your prog you accept (0 = not OK)")
    @app_commands.guild_only()
    async def limits(interaction: discord.Interaction, max_per_day: Optional[int] = None,
                     max_per_run: Optional[int] = None, drop_checkpoints: Optional[int] = None):
        await handlers.limits(ctx, interaction, max_per_day, max_per_run, drop_checkpoints)

    @tree.command(name="myschedule", description="Your signup and confirmed parties")
    @app_commands.guild_only()
    async def myschedule(interaction: discord.Interaction):
        await handlers.myschedule(ctx, interaction)
