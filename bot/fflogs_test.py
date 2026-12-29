"""/fflogs test: a player checks the FFLogs party check on whatever group they play with (Party Finder included).

They pick the fight, who's playing (Discord members and the character each brings, plus PF players typed as
Name@World) and what they mean to try, press ▶ Starting now, then 🏁 We're done (or ✖ Cancel test,
which throws the test party away). A party that already played is tested with 🕘 Already played: a log link gives the
fight and the times (bot/fflogs_past.py), and the search runs at once. The party lives in the server's
hidden test event for that fight (`runs.is_test`), so the real search, confidence check and notice run on it; the
result is posted in the server's parties channel (bot/prog_queue.post_notices). Test parties never count as play, ratings or
trust.
"""
import logging
from datetime import timedelta

import discord

from . import characters as ch
from . import prog_map, prog_queue
from .db import parse_iso
from .fflogs_past import read_past

log = logging.getLogger("raidbot")

TEST_MINUTES = 240             # a test not ended by then ends itself
MAX_OTHERS = 7
HEADER = ("🧪 **FFLogs test**: set up who's playing, press **▶ Starting now** when you pull, and **🏁 We're done** "
          "when you stop. I'll look for the log once, about {delay} minutes after, so upload it right away.")
PAST_HEADER = ("🕘 **FFLogs test of a party you already played**: **{fight}**, <t:{start}:f> to <t:{end}:t>.\n"
               "Add everyone who was in it and press **▶ Look it up**. I only take the fight and the times from your "
               "link and search for the log myself, to see if I'd have found it.")
LOOK_NOW = "Already uploaded? Press **🔎 Look now**."
NOBODY = ("Nobody in this party has a linked character, so I'd have nothing to look up. Link one with /character "
          "first, or add someone who has one.")


def _delay(ctx):
    return ctx.cfg.get("prog_party_delay_minutes", 15)


def _main(ctx, uid):
    chars = ch.list_characters(ctx.db, uid)
    return chars[0]["id"] if chars else None


class TestSetupView(discord.ui.View):
    """The private setup message. `members` maps discord id → character id (None: no linked character), the tester
    first; `pf` holds (name, world, lodestone id)."""

    def __init__(self, ctx, user_id, guild_id, channel_id, fights):
        super().__init__(timeout=1800)
        self.ctx, self.user_id, self.guild_id, self.channel_id = ctx, str(user_id), guild_id, channel_id
        self.fights = fights                                    # [(fight id, name)]
        self.fight_id = fights[0][0] if len(fights) == 1 else None
        self.members = {self.user_id: _main(ctx, user_id)}
        self.names = {}
        self.pf = []
        self.scenario = None
        self.past = None                                        # the already played party (fflogs_past.Past)
        self.notice = ""
        self.asked = None                                       # the party "Start anyway?" was asked about
        self.sync()

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.user_id

    # ------------------------------------------------------------ state

    def set_members(self, picked):
        """{discord id: display name} of the others; keeps the character already chosen for someone still in."""
        keep = {did: self.members.get(did, _main(self.ctx, did)) for did in picked if did != self.user_id}
        self.members = {self.user_id: self.members[self.user_id], **keep}
        self.names.update(picked)

    def known(self):
        return sum(1 for c in self.members.values() if c is not None) + len(self.pf)

    def asking(self):
        """Whether ▶ was pressed with this very party while too few of it are known (a changed party asks again)."""
        return self.asked == self._party()

    def _party(self):
        return dict(self.members), list(self.pf)

    def render(self):
        ctx = self.ctx
        fight = next((name for fid, name in self.fights if fid == self.fight_id), None)
        if self.past:
            lines = [PAST_HEADER.format(fight=fight, start=int(self.past.start.timestamp()),
                                        end=int(self.past.end.timestamp())), ""]
        else:
            lines = [HEADER.format(delay=_delay(ctx)), "", f"Fight: **{fight}**" if fight else "Fight: pick one below."]
        lines.append(f"Party ({len(self.members) + len(self.pf)}):")
        for did, cid in self.members.items():
            char = ctx.db.character(cid) if cid else None
            lines.append(f"• <@{did}>: {ch.label(char) if char else 'no linked character'}")
        lines += [f"• PF: {name}@{world}" for name, world, _ in self.pf]
        if self.scenario:
            lines.append(f"Testing: {prog_queue.SCENARIOS[self.scenario]}")
        need = ctx.cfg.get("prog_party_min_members", 4)
        if self.known() < need:
            lines.append(f"⚠ I need at least {need} of the party in the log to call it this party's, and I only know "
                         f"{self.known()} of you. Add party members or PF players.")
        unlinked = [did for did, cid in self.members.items() if cid is None]
        if self.user_id in unlinked:
            lines.append("⚠ You have no linked character, so I can't find you in the log. Link one with /character.")
        lines += [f"⚠ <@{did}> has no linked character, so I can't find them in the log." for did in unlinked
                  if did != self.user_id]
        lines += self.overlap_lines()
        if self.notice:
            lines += ["", self.notice]
        if self.asking():
            lines += ["", f"**Start anyway?** With only {self.known()} of you known I can't be sure which log is yours"
                      + (", so I'd show you the one I find and ask." if self.known() >= prog_queue.MAYBE_MIN else ".")]
        return "\n".join(lines)[:1990]

    def overlap_lines(self):
        """A warning (not a block) per running test that already has some of this party in it."""
        if self.past:
            return []
        by_tester = {}
        for r in self.ctx.db.running_tests_with(self.members):
            if r["tester_id"] != self.user_id:
                by_tester.setdefault(r["tester_id"], []).append(r["discord_id"])
        lines = []
        for tester, dids in by_tester.items():
            names = ["You" if d == self.user_id else f"<@{d}>" for d in sorted(dids, key=lambda d: d != self.user_id)]
            who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            verb = "'re" if who == "You" else (" is" if len(names) == 1 else " are")
            lines.append(f"⚠ {who}{verb} already in <@{tester}>'s running test. One test per group is enough: two "
                         "post two results for the same log.")
        return lines

    # ------------------------------------------------------------ components

    def sync(self):
        self.clear_items()
        fight = discord.ui.Select(placeholder="Fight", row=0, options=[
            discord.SelectOption(label=name[:100], value=str(fid), default=fid == self.fight_id)
            for fid, name in self.fights[:25]])
        fight.callback = self.pick_fight
        if not self.past:                              # else the log says which
            self.add_item(fight)
        others = [discord.Object(id=int(did)) for did in self.members if did != self.user_id]
        people = discord.ui.UserSelect(placeholder="Who else is playing (Discord members, up to 7)", row=1,
                                       min_values=0, max_values=max(1, MAX_OTHERS - len(self.pf)),
                                       default_values=others)
        people.callback = self.pick_people
        self.people = people
        self.add_item(people)
        options = []
        for did in self.members:
            chars = ch.list_characters(self.ctx.db, did)
            if len(chars) > 1:
                who = "You" if did == self.user_id else self.names.get(did, did)
                options += [discord.SelectOption(label=f"{who}: {ch.label(c)}"[:100], value=f"{did}:{c['id']}",
                                                 default=c["id"] == self.members[did]) for c in chars]
        if options:
            chars = discord.ui.Select(placeholder="Who brings which character", row=2, min_values=0,
                                      max_values=min(25, len(options)), options=options[:25])
            chars.callback = self.pick_chars
            self.chars = chars
            self.add_item(chars)
        scenario = discord.ui.Select(placeholder="What are you testing? (optional)", row=3, options=[
            discord.SelectOption(label=text[:100], value=key, default=key == self.scenario)
            for key, text in prog_queue.SCENARIOS.items()])
        scenario.callback = self.pick_scenario
        self.add_item(scenario)
        pf = discord.ui.Button(label="➕ PF player", style=discord.ButtonStyle.secondary, row=4)
        pf.callback = self.add_pf
        self.add_item(pf)
        if self.pf:
            drop = discord.ui.Button(label="➖ PF player", style=discord.ButtonStyle.secondary, row=4)
            drop.callback = self.drop_pf
            self.add_item(drop)
        ready = "▶ Look it up" if self.past else "▶ Starting now"
        go = discord.ui.Button(label="▶ Start anyway" if self.asking() else ready, style=discord.ButtonStyle.success, row=4,
                               disabled=self.fight_id is None)
        go.callback = self.go
        self.add_item(go)
        past = discord.ui.Button(label="↩ Not played yet" if self.past else "🕘 Already played",
                                 style=discord.ButtonStyle.secondary, row=4)
        past.callback = self.toggle_past
        self.add_item(past)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=4)
        cancel.callback = self.cancel
        self.add_item(cancel)

    async def redraw(self, interaction):
        self.sync()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=self.render(), view=self)
        else:
            await interaction.response.edit_message(content=self.render(), view=self)

    async def pick_fight(self, interaction):
        self.fight_id = int(interaction.data["values"][0])
        await self.redraw(interaction)

    async def pick_people(self, interaction):
        self.set_members({str(u.id): u.display_name for u in self.people.values if not u.bot})
        await self.redraw(interaction)

    async def pick_chars(self, interaction):
        picked = {}
        for value in interaction.data["values"]:
            did, cid = value.split(":")
            picked.setdefault(did, []).append(int(cid))
        for did, cids in picked.items():
            if did in self.members:                    # the one ticked before is still ticked: the new one wins
                self.members[did] = next((c for c in cids if c != self.members[did]), cids[0])
        await self.redraw(interaction)

    async def pick_scenario(self, interaction):
        self.scenario = interaction.data["values"][0]
        await self.redraw(interaction)

    async def add_pf(self, interaction):
        await interaction.response.send_modal(PfPlayerModal(self))

    async def drop_pf(self, interaction):
        await interaction.response.send_modal(RemovePfModal(self))

    async def toggle_past(self, interaction):
        if self.past is None:
            return await interaction.response.send_modal(PastModal(self))
        self.past, self.notice = None, ""
        await self.redraw(interaction)

    async def cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was started.", view=None)

    async def go(self, interaction):
        if (self.known() < self.ctx.cfg.get("prog_party_min_members", 4) and any(self.members.values())
                and not self.asking()):
            self.asked = self._party()
            return await self.redraw(interaction)
        try:
            pid = begin(self.ctx, self, self.ctx.now())
        except ValueError as e:
            self.notice = str(e)
            return await self.redraw(interaction)
        self.stop()
        if self.past:
            look_up_past(self.ctx, pid, self.past)
            where = _where(self.ctx, self.ctx.db.fflogs_test(pid))
            return await interaction.response.edit_message(
                content=f"🔎 Looking for the log now. I'll post the result in {where} in a few minutes.", view=None)
        await interaction.response.edit_message(content=running_text(self.ctx, pid), view=RunningView(pid))


class PastModal(discord.ui.Modal):
    def __init__(self, setup):
        super().__init__(title="A party you already played")
        self.setup = setup
        self.link = discord.ui.TextInput(placeholder="https://www.fflogs.com/reports/AbC123", max_length=300)
        self.add_item(discord.ui.Label(text="Its log link", component=self.link,
                                       description="From the last 7 days. If the log has more than one party, link one "
                                                   "of your pulls."))

    async def on_submit(self, interaction):
        v = self.setup
        await interaction.response.defer()
        past, problem = await read_past(v.ctx, v.user_id, self.link.value)
        if past:
            v.past, v.fight_id = past, past.fight_id
        v.notice = problem or ""
        await v.redraw(interaction)


class PfPlayerModal(discord.ui.Modal):
    def __init__(self, setup):
        super().__init__(title="PF player")
        self.setup = setup
        self.who = discord.ui.TextInput(placeholder="Lord Farquaad@Duloc", max_length=60)
        self.add_item(discord.ui.Label(text="Their character", component=self.who,
                                       description="As Name Surname@World. I check it on the Lodestone."))

    async def on_submit(self, interaction):
        v = self.setup
        await interaction.response.defer()
        v.notice = await add_pf_player(v.ctx, v, self.who.value)
        await v.redraw(interaction)


class RemovePfModal(discord.ui.Modal):
    def __init__(self, setup):
        super().__init__(title="Remove PF players")
        self.setup = setup
        self.pick = discord.ui.Select(min_values=1, max_values=len(setup.pf), options=[
            discord.SelectOption(label=f"{name}@{world}"[:100], value=str(i))
            for i, (name, world, _) in enumerate(setup.pf)])
        self.add_item(discord.ui.Label(text="Who isn't playing", component=self.pick))

    async def on_submit(self, interaction):
        v = self.setup
        v.notice = remove_pf_players(v, self.pick.values)
        await v.redraw(interaction)


def remove_pf_players(view, picked):
    """Take the PF players at the picked positions out of the test party. Returns the line to show."""
    gone = [view.pf[int(i)] for i in sorted(set(picked), key=int) if int(i) < len(view.pf)]
    view.pf = [p for p in view.pf if p not in gone]
    return "Removed " + ", ".join(f"{name}@{world}" for name, world, _ in gone) + "."


def _clash(ctx, view, name, world, lodestone_id, pf):
    return ch.party_clash(ctx.db, list(view.members), [("", *p) for p in pf], name, world, lodestone_id)


async def add_pf_player(ctx, view, text):
    """Check `Name Surname@World` on the Lodestone and add it to the test party. Returns the line to show."""
    from .lodestone import CharacterNotFound, LodestoneError
    name, at, world = (text or "").partition("@")
    if not at:
        return "Type it as Name Surname@World, like Lord Farquaad@Duloc."
    try:
        name, world = ch.parse_character(name, world)
    except ValueError as e:
        return str(e)
    if ctx.lodestone is None:
        return "I can't check the Lodestone on this bot, so I can't add PF players."
    try:
        profile = await ctx.lodestone.fetch_profile(name, world)
    except CharacterNotFound:
        return f"I couldn't find {name} on {world} on the Lodestone. Check the spelling and the world."
    except LodestoneError:
        return "I couldn't reach the Lodestone right now. Try again in a bit."
    clash = _clash(ctx, view, profile.name, profile.world, profile.lodestone_id, view.pf)
    if clash:
        return clash
    if len(view.members) + len(view.pf) >= 8:
        return "The party is full (8)."
    view.pf.append((profile.name, profile.world, profile.lodestone_id))
    return f"Added {profile.name}@{profile.world}."


# ---------------------------------------------------------------- starting and ending

def begin(ctx, view, now):
    """Make the test party (started now, or when the already played one did) in the server's hidden test event for the fight. Returns its id; raises
    ValueError with the text to show when it can't start."""
    if ctx.db.open_fflogs_test(view.user_id):
        raise ValueError("You already have a test running. Type /fflogs test to get its buttons back.")
    if view.fight_id is None:
        raise ValueError("Pick the fight first.")
    if not any(view.members.values()):
        raise ValueError(NOBODY)
    for name, world, lodestone_id in view.pf:                  # a member picked after their PF entry was typed
        clash = _clash(ctx, view, name, world, lodestone_id, [])
        if clash:
            raise ValueError(f"{clash} Remove the PF player (➖ PF player).")
    run_id = ctx.db.create_test_run(view.guild_id, view.fight_id, now)
    started = view.past.start if view.past else now
    slot_id = ctx.db.add_test_slot(run_id, started, TEST_MINUTES)
    pid = ctx.db.create_manual_party(slot_id, view.user_id, now, None)
    ctx.db.add_party_members(pid, [(did, "melee") for did in view.members])          # seats don't matter to a test
    day = ctx.db.party(pid)["slot_key"][:10]
    for did, cid in view.members.items():
        if cid:
            ctx.db.set_signup_character(run_id, [day], did, cid)
    for name, world, lodestone_id in view.pf:
        seat = ctx.db.add_pf_seat(pid, "melee", view.user_id, now)
        ctx.db.set_pf_character(seat, name, world, lodestone_id, view.user_id, now)
    ctx.db.set_party_started(pid, started)
    ctx.db.add_fflogs_test(pid, view.guild_id, view.channel_id, view.user_id, view.scenario, now,
                           given_code=view.past.code if view.past else None)
    log.info("FFLogs test party %s %s by %s: %s, %d players, %d known", pid,
             f"(already played, log {view.past.code}) added" if view.past else "started", view.user_id,
             next((name for fid, name in view.fights if fid == view.fight_id), "?"),
             len(view.members) + len(view.pf), view.known())
    return pid


def finish(ctx, party_id, now, ended=None):
    """The test is over: end the party (no play time; at `ended` when that was earlier) and queue its FFLogs search
    like any party's."""
    test = ctx.db.fflogs_test(party_id)
    if test is None or not ctx.db.end_fflogs_test(party_id, now):
        return False
    ctx.db.end_test_party(party_id, ended or now, test["tester_id"])
    prog_queue.enqueue_party_end(ctx, party_id)
    return True


def look_up_past(ctx, party_id, past):
    """A party that already played: it ended when its log did, and is searched for right away."""
    finish(ctx, party_id, ctx.now(), ended=past.end)
    ctx.db.rush_party_search(party_id, ctx.now())


def cancel(ctx, party_id):
    """Throw a running test away: nothing is searched, posted or counted. False when it isn't running."""
    gone = ctx.db.delete_running_test(party_id)
    if gone:
        log.info("FFLogs test party %s cancelled", party_id)
    return gone


def running_text(ctx, party_id):
    party = ctx.db.party(party_id)
    ends = parse_iso(party["started_utc"]) + timedelta(minutes=TEST_MINUTES)
    return (f"🧪 Test running since <t:{int(parse_iso(party['started_utc']).timestamp())}:t>. Have a good prog!\n"
            f"Press **🏁 We're done** when you stop. If you forget, it ends by itself <t:{int(ends.timestamp())}:R>.\n"
            "Lost this message? Type /fflogs test again to get it back.")


async def auto_end(ctx):
    """Minute loop: end tests that ran TEST_MINUTES and tell the tester in the parties channel. Returns the party
    ids."""
    from .services import find_channel
    ended = []
    for test in ctx.db.fflogs_tests_to_end(ctx.now() - timedelta(minutes=TEST_MINUTES)):
        if not finish(ctx, test["party_id"], ctx.now()):
            continue
        ended.append(test["party_id"])
        log.info("FFLogs test party %s ended by itself after %d hours", test["party_id"], TEST_MINUTES // 60)
        channel = await find_channel(ctx, results_channel(ctx, test["guild_id"]), warn=False)
        if channel is None:
            continue
        try:
            await channel.send(f"<@{test['tester_id']}> ⏰ Your FFLogs test ran for {TEST_MINUTES // 60} hours, so I "
                               f"ended it. I'll look for the log once, in about {_delay(ctx)} minutes. {LOOK_NOW}",
                               view=LookNowView(test["party_id"]), allowed_mentions=discord.AllowedMentions(
                                   users=[discord.Object(id=int(test["tester_id"]))]))
        except Exception:
            log.warning("could not tell the tester that FFLogs test %s ended", test["party_id"], exc_info=True)
    return ended


def _where(ctx, test):
    channel = results_channel(ctx, test["guild_id"])
    return f"<#{channel}>" if channel else "the parties channel"


async def _may_press(ctx, interaction, party_id, verb):
    """The test row when the presser started the test (or organizes); else answers them and returns None."""
    from .handlers import is_organizer
    test = ctx.db.fflogs_test(party_id)
    if test is None:
        await interaction.response.send_message("That test is gone.", ephemeral=True)
        return None
    if str(interaction.user.id) != test["tester_id"] and not is_organizer(ctx, interaction.user):
        await interaction.response.send_message(f"Only the player who started this test can {verb} it.",
                                                ephemeral=True)
        return None
    return test


async def press_done(ctx, interaction, party_id):
    test = await _may_press(ctx, interaction, party_id, "end")
    if test is None:
        return
    if not finish(ctx, party_id, ctx.now()):
        return await interaction.response.edit_message(content="This test already ended.", view=None)
    await interaction.response.edit_message(
        content=f"🏁 Done. Upload your log now: I'll look for it once, in about {_delay(ctx)} minutes, and post the "
                f"result in {_where(ctx, test)}. {LOOK_NOW}",
        view=LookNowView(party_id))


async def press_look_now(ctx, interaction, party_id):
    """The log is up already: search on the next minute instead of waiting."""
    test = await _may_press(ctx, interaction, party_id, "rush")
    if test is None:
        return
    if ctx.db.rush_party_search(party_id, ctx.now()):
        text = f"🔎 Looking for your log now. I'll post the result in {_where(ctx, test)} in a minute or two."
    else:
        text = f"I already looked for this log. The result is in {_where(ctx, test)}."
    await interaction.response.edit_message(content=text, view=None)


async def press_cancel(ctx, interaction, party_id):
    if await _may_press(ctx, interaction, party_id, "cancel") is None:
        return
    if not cancel(ctx, party_id):
        return await interaction.response.edit_message(content="This test already ended.", view=None)
    await interaction.response.edit_message(content="✖ Test cancelled. Nothing will be looked up or posted.",
                                            view=None)


class TestDoneButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fftdone:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="🏁 We're done", style=discord.ButtonStyle.primary,
                                           custom_id=f"fftdone:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_done(interaction.client.ctx, interaction, self.party_id)


class TestCancelButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fftcancel:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="✖ Cancel test", style=discord.ButtonStyle.danger,
                                           custom_id=f"fftcancel:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_cancel(interaction.client.ctx, interaction, self.party_id)


class LookNowButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fftnow:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="🔎 Look now", style=discord.ButtonStyle.primary,
                                           custom_id=f"fftnow:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_look_now(interaction.client.ctx, interaction, self.party_id)


class LookNowView(discord.ui.View):
    def __init__(self, party_id):
        super().__init__(timeout=None)
        self.add_item(LookNowButton(party_id))


class RunningView(discord.ui.View):
    def __init__(self, party_id):
        super().__init__(timeout=None)
        self.add_item(TestDoneButton(party_id))
        self.add_item(TestCancelButton(party_id))


# ---------------------------------------------------------------- the command

NO_CHANNEL = ("Test results go to the parties channel, and this server doesn't have one. Ask an organizer to set it "
              "with /settings.")


def results_channel(ctx, guild_id):
    """Where a test's result and its ⏰ go: the server's parties channel (never where the command was typed)."""
    from .services import server_setting
    return server_setting(ctx, guild_id, "parties_channel_id")


def test_fights(ctx):
    """[(fight id, name)] of the fights the FFLogs check can read."""
    ids = {t.fight_id for t in prog_map.load_targets(ctx)}
    return [(f["id"], f["name"]) for f in ctx.db.fights() if f["id"] in ids]


async def start(ctx, interaction):
    if not prog_queue.enabled(ctx):
        return await interaction.response.send_message("FFLogs checks are off right now.", ephemeral=True)
    running = ctx.db.open_fflogs_test(interaction.user.id)
    if running:                              # the private message may be dismissed or gone: show it again
        pid = running["party_id"]
        return await interaction.response.send_message(running_text(ctx, pid), view=RunningView(pid), ephemeral=True)
    if not results_channel(ctx, interaction.guild_id):
        return await interaction.response.send_message(NO_CHANNEL, ephemeral=True)
    fights = test_fights(ctx)
    if not fights:
        return await interaction.response.send_message("No fight has FFLogs data yet.", ephemeral=True)
    view = TestSetupView(ctx, interaction.user.id, interaction.guild_id, interaction.channel_id, fights)
    await interaction.response.send_message(view.render(), view=view, ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())
