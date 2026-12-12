"""Buttons on a party's message in its thread: "Party ended" (any member, organizers can override or undo),
"Edit composition" (organizers), and the "Why was I swapped?" button on the swap notice.

The buttons are DynamicItems: the party (or change) id is in the custom_id, so they work after a restart.
The logic lives in plain async functions that take `ctx`, so tests can call them with fake interactions.
"""
import json
import logging

import discord

from datetime import timedelta

from .db import parse_iso
from .parties import minutes_played, post_party_rating_prompt, reason_label, refresh_party_message, say_in_thread
from .votes import expected_end, slot_end

log = logging.getLogger("raidbot")


def _is_organizer(ctx, user):
    from .handlers import is_organizer
    return is_organizer(ctx, user)


async def _reply(interaction, text, **kwargs):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


# ---------------------------------------------------------------- the buttons under a party message

class PartyEndedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pend:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="Party ended", style=discord.ButtonStyle.success,
                                           custom_id=f"pend:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_end(interaction.client.ctx, interaction, self.party_id)


class PartyEditButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pedit:(?P<party>[0-9]+)"):
    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="Edit composition", style=discord.ButtonStyle.secondary,
                                           custom_id=f"pedit:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await open_edit_panel(interaction.client.ctx, interaction, self.party_id)


class PartyHelpButton(discord.ui.DynamicItem[discord.ui.Button], template=r"phelp:(?P<party>[0-9]+)"):
    """Ask for help with the party (flags it for the organizers and pings the helpers), or say help arrived."""

    def __init__(self, party_id, asked=False):
        super().__init__(discord.ui.Button(label="✅ Help received" if asked else "🚩 Request help",
                                           style=discord.ButtonStyle.secondary, custom_id=f"phelp:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_help(interaction.client.ctx, interaction, self.party_id)


class PartyStartedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pstart:(?P<party>[0-9]+)"):
    """Press when the lockout really starts: the automatic end becomes this moment plus the slot's length."""

    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="🎮 We started", style=discord.ButtonStyle.primary,
                                           custom_id=f"pstart:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_start(interaction.client.ctx, interaction, self.party_id)


class PartyFinishedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pfinish:(?P<party>[0-9]+)"):
    """After an automatic end: press when the party really finished (once, within an hour)."""

    def __init__(self, party_id):
        super().__init__(discord.ui.Button(label="🏁 We actually finished", style=discord.ButtonStyle.primary,
                                           custom_id=f"pfinish:{party_id}"))
        self.party_id = int(party_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["party"]))

    async def callback(self, interaction):
        await press_finish(interaction.client.ctx, interaction, self.party_id)


class PartyActionsView(discord.ui.View):
    def __init__(self, party_id, asked=False, can_start=False, can_finish=False):
        super().__init__(timeout=None)
        if can_start:
            self.add_item(PartyStartedButton(party_id))
        if can_finish:
            self.add_item(PartyFinishedButton(party_id))
        self.add_item(PartyEndedButton(party_id))
        self.add_item(PartyHelpButton(party_id, asked))
        self.add_item(PartyEditButton(party_id))

    @classmethod
    def of(cls, party, now=None):
        """The buttons a party has now: "We started" until it starts or ends, "We actually finished" after an
        automatic end until it is pressed or (when `now` is given) its hour is over."""
        keys = party.keys()
        col = lambda name: party[name] if name in keys else None              # noqa: E731
        return cls(party["id"], bool(col("help_requested_utc")),
                   can_start=not col("started_utc") and not col("ended_utc"),
                   can_finish=col("ended_by") == "auto" and not col("finished_utc")
                   and (now is None or finish_open(party, now)))


FINISH_HOURS = 1        # "We actually finished" is refused this long after the automatic end


def finish_open(party, now):
    """Whether "We actually finished" can still be pressed: within FINISH_HOURS of the automatic end."""
    return now - parse_iso(party["ended_utc"]) <= timedelta(hours=FINISH_HOURS)
START_EARLY_MINUTES = 30


def _can_press(ctx, interaction, party_id):
    me = str(interaction.user.id)
    return me in {m["discord_id"] for m in ctx.db.party_members(party_id)} or _is_organizer(ctx, interaction.user)


async def press_start(ctx, interaction, party_id):
    """🎮 We started: record when the lockout really started (once), so the party ends that long after it."""
    party, now = ctx.db.party(party_id), ctx.now()
    if party is None or party["status"] not in ("confirmed", "done"):
        return await _reply(interaction, "That party is not active.")
    if not _can_press(ctx, interaction, party_id):
        return await _reply(interaction, "Only the players in this party (or organizers) can press this.")
    if party["started_utc"]:
        return await _reply(interaction, "The start was already recorded at "
                                         f"{discord.utils.format_dt(parse_iso(party['started_utc']), 't')}.")
    start = parse_iso(party["start_utc"])
    if party["ended_utc"] or now >= slot_end(party):
        return await _reply(interaction, "This slot is already over, so the start can't change any more.")
    if now < start - timedelta(minutes=START_EARLY_MINUTES):
        return await _reply(interaction, f"You can press this from {START_EARLY_MINUTES} minutes before the slot "
                                         f"starts ({discord.utils.format_dt(start, 'R')}).")
    if not ctx.db.set_party_started(party_id, now):
        return await _reply(interaction, "Someone just recorded the start.")
    ends = discord.utils.format_dt(expected_end(ctx.db.party(party_id)), "t")
    await _reply(interaction, f"🎮 Got it, have a good prog! I'll end the party automatically at {ends}. If you finish "
                              "earlier, press **Party ended**.")
    await refresh_party_message(ctx, party_id)
    await say_in_thread(ctx, party_id, f"🎮 <@{interaction.user.id}> started the lockout at "
                                       f"{discord.utils.format_dt(now, 't')}. The party ends automatically at {ends}.")


async def press_finish(ctx, interaction, party_id):
    """🏁 We actually finished: after an automatic end, record when the party really finished (once, within an hour)."""
    party, now = ctx.db.party(party_id), ctx.now()
    if party is None or party["status"] not in ("confirmed", "done"):
        return await _reply(interaction, "That party is not active.")
    if not _can_press(ctx, interaction, party_id):
        return await _reply(interaction, "Only the players in this party (or organizers) can press this.")
    if not party["ended_utc"] or party["ended_by"] != "auto":
        return await _reply(interaction, "This is for after I end a party automatically. To end it yourself, press "
                                         "**Party ended**.")
    if party["finished_utc"]:
        return await _reply(interaction, "The real end was already recorded at "
                                         f"{discord.utils.format_dt(parse_iso(party['finished_utc']), 't')}.")
    if not finish_open(party, now):
        return await _reply(interaction, "It's been more than an hour since the party ended automatically, so I can't "
                                         "record a later finish any more.")
    started = parse_iso(party["started_utc"] or party["start_utc"])
    if not ctx.db.set_party_finished(party_id, now, max(0, round((now - started).total_seconds() / 60))):
        return await _reply(interaction, "Someone just recorded the end.")
    await _reply(interaction, "🏁 Thanks! I noted the real end. This keeps your play time right and helps us find the "
                              "right logs for your prog.")
    from .prog_queue import party_finished
    party_finished(ctx, party_id)                     # FFLogs: search up to the real end
    await refresh_party_message(ctx, party_id)
    await say_in_thread(ctx, party_id, f"🏁 <@{interaction.user.id}> recorded the real end: "
                                       f"{discord.utils.format_dt(now, 't')}.")


class WhySwappedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pwhy:(?P<change>[0-9]+)"):
    def __init__(self, change_id):
        super().__init__(discord.ui.Button(label="Why was I swapped?", style=discord.ButtonStyle.primary,
                                           custom_id=f"pwhy:{change_id}"))
        self.change_id = int(change_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["change"]))

    async def callback(self, interaction):
        await show_reason(interaction.client.ctx, interaction, self.change_id)


class WhySwappedView(discord.ui.View):
    def __init__(self, change_id):
        super().__init__(timeout=None)
        self.add_item(WhySwappedButton(change_id))


async def show_reason(ctx, interaction, change_id):
    """Ephemeral: the reason an organizer gave. Only the player who was taken out (and organizers) can read it.
    The log outlives the party, so this still works after the party was deleted."""
    change = ctx.db.change(change_id)
    me = str(interaction.user.id)
    organizer = _is_organizer(ctx, interaction.user)
    if change is None or change["kind"] not in ("swap", "remove") or not (me == change["player_id"] or organizer):
        return await _reply(interaction, "This notice is not about you.")
    verb = "swapped out" if change["kind"] == "swap" else "taken out of the party"
    if (json.loads(change["detail_json"]) if change["detail_json"] else {}).get("disband"):
        verb = "taken out because the party was cancelled"
    who = "You were" if me == change["player_id"] else f"<@{change['player_id']}> was"
    await _reply(interaction, f"{who} {verb} by <@{change['actor_id']}>.\n"
                              f"**Reason:** {reason_label(change['reason_code'], change['reason_text'])}")


# ---------------------------------------------------------------- party ended

async def press_end(ctx, interaction, party_id):
    party = ctx.db.party(party_id)
    me = str(interaction.user.id)
    if party is None or party["status"] not in ("confirmed", "done"):
        return await _reply(interaction, "That party is not active.")
    member = me in {m["discord_id"] for m in ctx.db.party_members(party_id)}
    organizer = _is_organizer(ctx, interaction.user)
    if not (member or organizer):
        return await _reply(interaction, "Only the players in this party (or organizers) can end it.")
    start = parse_iso(party["start_utc"])
    if party["ended_utc"]:
        when = discord.utils.format_dt(parse_iso(party["ended_utc"]), "t")
        if organizer and party["ended_by"] == "auto" and expected_end(party) <= ctx.now():
            return await _reply(interaction, f"This party ended automatically at {when}, when its time ran out, so "
                                             "undoing it would only end it again. If it was still going, a member "
                                             "can press **🏁 We actually finished** (within an hour of the end).")
        if organizer:
            view = UndoEndView(ctx, party_id, me)
            return await _reply(interaction, f"This party was marked ended at {when}. Undo it? Play time is removed "
                                             "and it counts as running again until its automatic end.", view=view)
        return await _reply(interaction, f"This party was already marked ended at {when}.")
    if ctx.now() < start:
        return await _reply(interaction, f"The slot has not started yet: it starts {discord.utils.format_dt(start, 'R')}.")
    override = organizer and not member
    view = EndConfirmView(ctx, party_id, me, override)
    what = "End it for everyone (organizer override)?" if override else "Mark it as ended?"
    await _reply(interaction, f"**Party {party['party_index'] + 1}**: {what} This opens the ratings for all of "
                              "you and stops edits being needed. Only press Yes if you really finished.", view=view)


class EndConfirmView(discord.ui.View):
    def __init__(self, ctx, party_id, user_id, override):
        super().__init__(timeout=120)
        self.ctx, self.party_id, self.user_id, self.override = ctx, party_id, str(user_id), override

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.user_id

    @discord.ui.button(label="Yes, it ended", style=discord.ButtonStyle.success)
    async def yes(self, interaction, button):
        self.stop()
        await confirm_end(self.ctx, interaction, self.party_id, self.override)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing changed.", view=None)


async def confirm_end(ctx, interaction, party_id, override):
    now = ctx.now()
    party = ctx.db.party(party_id)
    if party is None or party["ended_utc"]:
        return await interaction.response.edit_message(content="Someone already ended this party.", view=None)
    if now < parse_iso(party["start_utc"]):
        return await interaction.response.edit_message(content="The slot has not started yet.", view=None)
    if not ctx.db.end_party(party_id, now, interaction.user.id, minutes_played(party, now),
                            actor_id=interaction.user.id, override=override, scheduled_end=slot_end(party)):
        return await interaction.response.edit_message(content="Someone already ended this party.", view=None)
    await interaction.response.edit_message(content="✅ Marked as ended. The rating button is in the thread.", view=None)
    from .prog_queue import enqueue_party_end
    enqueue_party_end(ctx, party_id)                 # look the members up on FFLogs once the logs are up
    await refresh_party_message(ctx, party_id)
    await post_party_rating_prompt(ctx, party_id)


class UndoEndView(discord.ui.View):
    def __init__(self, ctx, party_id, user_id):
        super().__init__(timeout=120)
        self.ctx, self.party_id, self.user_id = ctx, party_id, str(user_id)

    async def interaction_check(self, interaction):
        return str(interaction.user.id) == self.user_id

    @discord.ui.button(label="Undo end", style=discord.ButtonStyle.danger)
    async def undo(self, interaction, button):
        self.stop()
        if _is_organizer(self.ctx, interaction.user) and self.ctx.db.undo_end_party(self.party_id, self.ctx.now(),
                                                                                    interaction.user.id):
            await interaction.response.edit_message(content="↩ The party is running again.", view=None)
            await refresh_party_message(self.ctx, self.party_id)
        else:
            await interaction.response.edit_message(content="Nothing to undo.", view=None)


# ---------------------------------------------------------------- help requests

def _can_ask_help(ctx, interaction, party_id):
    me = str(interaction.user.id)
    return (me in {m["discord_id"] for m in ctx.db.party_members(party_id)} or _is_organizer(ctx, interaction.user))


async def press_help(ctx, interaction, party_id):
    party = ctx.db.party(party_id)
    if party is None or party["status"] not in ("confirmed", "done"):
        return await _reply(interaction, "That party is not active.")
    if not _can_ask_help(ctx, interaction, party_id):
        return await _reply(interaction, "Only the players in this party (or organizers) can ask for help.")
    if party["help_requested_utc"]:
        ctx.db.clear_party_help(party_id)
        await _reply(interaction, "✅ Marked as helped. The flag is gone.")
        await refresh_party_message(ctx, party_id)
        return await _say_in_thread(ctx, party, f"✅ <@{interaction.user.id}> says Party {party['party_index'] + 1} got help.")
    await interaction.response.send_modal(HelpModal(ctx, party_id))


class HelpModal(discord.ui.Modal):
    """What is wrong, and who sees it: the party thread and the organizers (default), or only the organizers."""

    def __init__(self, ctx, party_id):
        super().__init__(title="Request help")
        self.ctx, self.party_id = ctx, party_id
        self.note = discord.ui.TextInput(label="What is wrong? (optional)", required=False, max_length=200,
                                         style=discord.TextStyle.paragraph,
                                         placeholder="e.g. someone is late, you're in the wrong party, someone is being a bad noodle")
        self.add_item(self.note)
        self.who = discord.ui.Select(min_values=1, max_values=1, options=[
            discord.SelectOption(label="The party and the organizers", value="public", default=True,
                                 description="Your party sees the request in the thread."),
            discord.SelectOption(label="Only the organizers (private)", value="private",
                                 description="Nothing shows in the thread; only organizers read it.")])
        self.add_item(discord.ui.Label(text="Who should see it?", component=self.who))

    async def on_submit(self, interaction):
        ctx = self.ctx
        party = ctx.db.party(self.party_id)
        if party is None or party["status"] not in ("confirmed", "done"):
            return await _reply(interaction, "That party is not active.")
        note = (self.note.value or "").strip()
        private = (self.who.values or ["public"])[0] == "private"
        run = ctx.db.run(party["run_id"])
        if private:
            await interaction.response.defer(ephemeral=True)       # Discord calls follow; answer within 3 s
            told = await _tell_organizers(ctx, run, party, interaction.user.id, note, private=True)
            if told == "public":
                return await _reply(interaction, "⚠ The organizers' channel on this server can be read by everyone, "
                                    "so I can't send this privately. Please message an organizer directly, or send "
                                    "it again with the party option.")
            return await _reply(interaction, "🔒 Sent to the organizers only. Your party won't see this request."
                                if told else "⚠ I couldn't reach the organizers (no reminder channel is set). "
                                "Please contact an organizer directly.")
        await interaction.response.defer(ephemeral=True)          # Discord calls follow; answer within 3 s
        ctx.db.set_party_help(self.party_id, interaction.user.id, note, ctx.now())
        await refresh_party_message(ctx, self.party_id)
        told = await _tell_organizers(ctx, run, party, interaction.user.id, note, private=False)
        role = ctx.db.helper_role(run["fight_id"], run["guild_id"])
        org = None
        if not told and run["guild_id"]:                           # no organizers channel: ping them here as before
            from .services import server_setting
            org = server_setting(ctx, run["guild_id"], "organizer_role_id")
            role = role or (int(org) if org else None)
        await _reply(interaction, "🚩 Help requested. " + (
            "The organizers have been told, and your party can see the request in the thread." if told or org else
            "Your party can see the request in the thread. No organizer channel or role is set on this server, so "
            "please also message an organizer directly."))
        ping = f"<@&{role}> " if role else ""
        await _say_in_thread(ctx, party, f"{ping}🚩 <@{interaction.user.id}> asks for help with "
                                         f"**Party {party['party_index'] + 1}**" + (f": {note}" if note else "."),
                             roles=True)


async def _tell_organizers(ctx, run, party, user_id, note, *, private):
    """Post the help request in the organizers' reminder channel (pinging the organizer role) with a link to the
    party's thread. Returns True when sent, False when there is no such channel or Discord refused, and "public"
    (nothing sent) for a private request when that channel can be read by everyone."""
    from .confirmations import thread_url
    from .services import find_channel, server_setting
    channel = await find_channel(ctx, server_setting(ctx, run["guild_id"], "reminder_channel_id"))
    if channel is None:
        return False
    if private and channel_is_public(channel):
        return "public"
    org = server_setting(ctx, run["guild_id"], "organizer_role_id")
    url = thread_url(run, ctx.db.party_thread_id(party))
    start = parse_iso(party["start_utc"])
    text = (f"{f'<@&{org}> ' if org else ''}{'🔒 **Private** help request' if private else '🚩 Help request'} "
            f"from <@{user_id}> for **{run['name']} · Party {party['party_index'] + 1}** "
            f"({discord.utils.format_dt(start, 'f')})" + (f": {note}" if note else ".")
            + (" The party can't see this." if private else "") + (f"\n{url}" if url else ""))
    try:
        await channel.send(text[:1990], allowed_mentions=discord.AllowedMentions(
            users=False, everyone=False, roles=[discord.Object(id=int(org))] if org else False))
    except Exception:
        log.exception("could not tell the organizers about the help request of party %s", party["id"])
        return False
    return True


def channel_is_public(channel):
    """Whether @everyone can read this channel. Unknown (no guild or permissions to look at) counts as not public."""
    guild, perms_for = getattr(channel, "guild", None), getattr(channel, "permissions_for", None)
    if guild is None or perms_for is None:
        return False
    try:
        return bool(perms_for(guild.default_role).view_channel)
    except Exception:
        return False


async def _say_in_thread(ctx, party, text, roles=False):
    from .parties import thread_of
    thread = await thread_of(ctx, party)
    if thread is None:
        return
    try:
        await thread.send(text, allowed_mentions=discord.AllowedMentions(users=False, roles=roles, everyone=False))
    except Exception:
        log.exception("could not post the help message for party %s", party["id"])


# ---------------------------------------------------------------- edit composition (organizers)

async def open_edit_panel(ctx, interaction, party_id):
    """"Edit composition": the slot editor (see slot_editor.py)."""
    from .slot_editor import open_edit_panel as open_slot_editor
    await open_slot_editor(ctx, interaction, party_id)
