"""Posting approved parties to Discord and the "Rate your party" prompts. Thin layer over the database.

`ctx.get_channel` is an async callable (channel id -> channel or thread) that the bot sets. Tests pass fakes.
"""
import logging

import discord

from .config import ROLES, role_label
from .db import parse_iso
from .services import checkpoint_label, day_label, find_channel
from .votes import cleanup_days, slot_end, window_closes
from .views import RatePromptView
from .party_views import PartyActionsView

log = logging.getLogger("raidbot")

NO_PING = discord.AllowedMentions(users=True, roles=False, everyone=False)
RATE_PROMPT = ("This {what} has ended. Please share your feedback on the party's quality so we can continue creating "
               "strong parties for prog.")


def party_message(run, slot, party, members, checkpoints, characters=None):
    """The announcement for one party: when it is and its target (two lines, plus an ended line). The member list is
    deliberately not repeated here: it lives in the confirmation message.

    `characters` is {discord_id: characters row or None} (db.party_member_characters); without it no character is shown."""
    start = parse_iso(slot["start_utc"])
    lines = [
        f"**Party {party['party_index'] + 1}** · {discord.utils.format_dt(start, 'F')} "
        f"({discord.utils.format_dt(start, 'R')})",
        f"Target: {checkpoint_label(checkpoints, party['target_idx'])}",
    ]
        
    if party["help_requested_utc"] and not party["ended_utc"]:
        note = f": {party['help_note']}" if party["help_note"] else ""
        lines.append(f"🚩 **Help requested** by <@{party['help_by']}>{note}")
    if party["ended_utc"]:
        lines.extend([
            "---",
            f"✅ Ended {discord.utils.format_dt(parse_iso(party['ended_utc']), 't')}"
        ])
        
    return "\n".join(lines)


async def party_thread(ctx, run, slot, party, channel):
    """The party's own thread, created in `channel` the first time. Raises when Discord refuses or it is gone."""
    if party["thread_id"]:
        thread = await ctx.get_channel(int(party["thread_id"]))
        if thread is None:
            raise RuntimeError("thread not found")
        return thread
    name = f" · {day_label(slot['slot_key'][:10])} {slot['slot_key'][11:16]} · Party {party['party_index'] + 1}"
    thread = await channel.create_thread(name=(run["name"][:100 - len(name)] + name), auto_archive_duration=10080,
                                         type=discord.ChannelType.public_thread)
    ctx.db.set_party_thread(party["id"], thread.id)
    return thread


async def post_day_parties(ctx, run, day, channel):
    """Create one thread per approved party of the day and post its message there, then ask its members to confirm.
    Returns (parties posted, errors).

    Safe to run again after a failure: a party that has a thread reuses it and a party that was announced is skipped.
    """
    checkpoints = ctx.db.checkpoints(run["fight_id"])
    posted, errors = 0, []
    for slot, parties in ctx.db.approved_slots(run["id"], day):
        todo = [(p, m) for p, m in parties if not p["message_id"]]
        if not todo:
            continue
        for party, members in todo:
            where = f"{slot['slot_key']} party {party['party_index'] + 1}"
            try:
                thread = await party_thread(ctx, run, slot, party, channel)
            except Exception as e:
                log.exception("could not create the thread for %s", where)
                errors.append(f"{where}: {e}")
                continue
            try:
                msg = await thread.send(party_message(run, slot, party, members, checkpoints,
                                                      ctx.db.party_member_characters(party["id"])),
                                        allowed_mentions=NO_PING, view=PartyActionsView(party["id"], bool(party["help_requested_utc"])))
            except Exception as e:
                log.exception("could not post %s", where)
                errors.append(f"{where}: {e}")
                continue
            ctx.db.set_party_message(party["id"], msg.id)
            posted += 1
        from .confirmations import thread_prompt              # ask whoever has not confirmed yet, in their thread
        err = await thread_prompt(ctx, slot["id"])
        if err:
            errors.append(f"{slot['slot_key']}: {err}")
    return posted, errors


async def post_rating_prompts(ctx):
    """Once a slot has ended (and the window is open), post the rate button of each party not prompted yet in its
    thread: one message per party thread; parties posted before share one message in their slot's thread.

    Marked as posted only after Discord accepted the message, so a failure is retried next minute; a thread that is
    gone is given up on. Nothing about votes goes into the message. Returns the number of messages posted.
    """
    now = ctx.now()
    if ctx.get_channel is None:
        return 0
    groups, days_of = {}, {}                               # thread id -> parties posted there; guild -> days
    for p in ctx.db.parties_awaiting_rating():
        if p["guild_id"] not in days_of:
            days_of[p["guild_id"]] = cleanup_days(ctx.db, ctx.cfg, p["guild_id"])
        if slot_end(p) > now:
            continue
        if now > window_closes(p, ctx.cfg, days_of[p["guild_id"]]):   # missed (bot down): stop loading it
            ctx.db.mark_party_rating_posted(p["id"], now)
            continue
        groups.setdefault(ctx.db.party_thread_id(p), []).append(p)
    sent = 0
    for thread_id, parties in groups.items():
        thread = await find_channel(ctx, thread_id)
        if thread is None:                                 # deleted, archived out of reach, or no access: stop trying
            log.warning("thread %s for %s is gone; no rating prompt (players can use /rate)",
                        thread_id, parties[0]["slot_key"])
        else:
            try:
                own = len(parties) == 1 and parties[0]["thread_id"]      # a party's own thread, not a shared slot one
                await thread.send(RATE_PROMPT.format(what="party" if own else "slot"), view=RatePromptView(parties))
            except Exception:
                log.exception("could not post the rating prompt for %s", parties[0]["slot_key"])
                continue
            sent += 1
        for p in parties:
            ctx.db.mark_party_rating_posted(p["id"], now)
    return sent
