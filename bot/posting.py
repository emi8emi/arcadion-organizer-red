"""Posting approved parties to Discord and the "Rate your party" prompts. Thin layer over the database.

`ctx.get_channel` is an async callable (channel id -> channel or thread) that the bot sets. Tests pass fakes.
"""
import asyncio
import logging

import discord

from .config import ROLES, role_label
from .db import parse_iso
from . import retries
from .services import joined, checkpoint_label, day_label, find_channel, server_setting
from .votes import cleanup_days, expected_end, party_end, slot_end, window_closes
from .views import RatePromptView
from .party_views import PartyActionsView

log = logging.getLogger("raidbot")

NO_PING = discord.AllowedMentions(users=True, roles=False, everyone=False)
RATE_PROMPT = ("This {what} has ended. Please share your feedback on the party's quality so we can continue creating "
               "strong parties for prog.")


def _with_slot(slot, party):
    """The party's columns over its slot's (start_utc, minutes), for expected_end on a bare parties row."""
    return {**{k: slot[k] for k in slot.keys()}, **{k: party[k] for k in party.keys()}}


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
    if party["started_utc"] and not party["ended_utc"]:
        lines.append(f"🎮 Started {discord.utils.format_dt(parse_iso(party['started_utc']), 't')} · ends automatically "
                     f"{discord.utils.format_dt(expected_end(_with_slot(slot, party)), 't')}")
    if party["ended_utc"]:
        lines.extend([
            "---",
            f"✅ Ended {discord.utils.format_dt(parse_iso(party['finished_utc']), 't')} (time ran out "
            f"{discord.utils.format_dt(parse_iso(party['ended_utc']), 't')})" if party["finished_utc"] else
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
    name = f" · {day_label(slot['slot_key'][:10])} {slot['slot_key'][11:16]} ET · Party {party['party_index'] + 1}"
    thread = await channel.create_thread(name=(run["name"][:100 - len(name)] + name), auto_archive_duration=10080,
                                         type=discord.ChannelType.public_thread)
    ctx.db.set_party_thread(party["id"], thread.id)
    return thread


_posting = {}                                             # (run id, day) -> lock: one posting of a day at a time


async def post_day_parties(ctx, run, day, channel, skip_ended=False):
    """Create one thread per approved party of the day and post its message there, then ask its members to confirm.
    Returns (parties posted, errors).

    Safe to run again after a failure: a party that has a thread reuses it and a party that was announced is skipped.
    Two postings of the same day (approve pressed twice, or approve while a retry posts it) take turns, so the second
    finds the parties posted instead of making a second thread for each.
    """
    lock = _posting.setdefault((run["id"], day), asyncio.Lock())
    async with lock:
        return await _post_day_parties(ctx, run, day, channel, skip_ended)


async def _post_day_parties(ctx, run, day, channel, skip_ended):
    checkpoints = ctx.db.checkpoints(run["fight_id"])
    posted, errors, refused = 0, [], False
    for slot, parties in ctx.db.approved_slots(run["id"], day):
        todo = [(p, m) for p, m in parties if not p["message_id"]]
        if not todo or (skip_ended and slot_end(slot) <= ctx.now()):
            continue
        slot_refused = False
        for party, members in todo:
            where = f"{slot['slot_key']} party {party['party_index'] + 1}"
            try:
                thread = await party_thread(ctx, run, slot, party, channel)
            except Exception as e:
                log.exception("could not create the thread for %s", where)
                errors.append(f"{where}: {e}")
                slot_refused = slot_refused or isinstance(e, discord.Forbidden)
                continue
            try:
                msg = await thread.send(party_message(run, slot, party, members, checkpoints,
                                                      ctx.db.party_member_characters(party["id"])),
                                        allowed_mentions=NO_PING, view=PartyActionsView.of(party))
            except Exception as e:
                log.exception("could not post %s", where)
                errors.append(f"{where}: {e}")
                slot_refused = slot_refused or isinstance(e, discord.Forbidden)
                continue
            ctx.db.set_party_message(party["id"], msg.id)
            posted += 1
        from .confirmations import thread_prompt              # ask whoever has not confirmed yet, in their thread
        if slot_refused:                                      # retried with the day (below): don't store it twice
            with retries.covered():
                err = await thread_prompt(ctx, slot["id"])
        else:
            err = await thread_prompt(ctx, slot["id"])
        if err:
            errors.append(f"{slot['slot_key']}: {err}")
        refused = refused or slot_refused
    if refused:                                            # missing permission: post them once it is given
        await retries.add(ctx, "post_day", day_retry_key(run, day), guild_id=run["guild_id"], channel_id=channel.id,
                          payload={"run_id": run["id"], "day": day}, error="Forbidden",
                          what=f"post the parties of {day_label(day)} in **{run['name']}** (I need Create Public "
                               "Threads and Send Messages in Threads)")
    return posted, errors


async def send_rate_prompt(thread, parties):
    own = len(parties) == 1 and parties[0]["thread_id"]          # a party's own thread, not a shared slot one
    await thread.send(RATE_PROMPT.format(what="party" if own else "slot"), view=RatePromptView(parties))


@retries.runner("rate_prompt")
async def _retry_rate_prompt(ctx, payload):
    from .votes import rating_open, run_cleanup_days
    now = ctx.now()
    parties = [p for p in (ctx.db.party(i) for i in payload["party_ids"])
               if p is not None and rating_open(p, ctx.cfg, now, run_cleanup_days(ctx.db, ctx.cfg, p["run_id"]))]
    if not parties:
        return None                                          # the rating window closed meanwhile
    thread = await ctx.get_channel(int(payload["thread_id"]))
    if thread is None:
        return None
    await send_rate_prompt(thread, parties)
    return True


def day_retry_key(run, day):
    return f"{run['id']}:{day}"


@retries.runner("post_day")
async def _retry_post_day(ctx, payload):
    run = ctx.db.run(payload["run_id"])
    if run is None:
        return None
    now = ctx.now()
    if not any(slot_end(s) > now and any(not p["message_id"] for p, _ in ps)
               for s, ps in ctx.db.approved_slots(run["id"], payload["day"])):
        return None                                        # posted meanwhile, or those slots are over
    channel_id = server_setting(ctx, run["guild_id"], "parties_channel_id")
    if not channel_id:
        return None
    channel = await ctx.get_channel(int(channel_id))       # a refusal here is a missing permission too
    if channel is None:
        return None
    _, errors = await post_day_parties(ctx, run, payload["day"], channel, skip_ended=True)
    return None if errors else True                        # refused again: counted by add(); anything else: give up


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
        if not joined(ctx, p["guild_id"]):
            continue
        if p["guild_id"] not in days_of:
            days_of[p["guild_id"]] = cleanup_days(ctx.db, ctx.cfg, p["guild_id"])
        if party_end(p) > now:                             # its automatic end ("We started" moves it)
            continue
        if now > window_closes(p, ctx.cfg, days_of[p["guild_id"]]):   # missed (bot down): stop loading it
            ctx.db.mark_party_rating_posted(p["id"], now)
            continue
        groups.setdefault(ctx.db.party_thread_id(p), []).append(p)
    sent = 0
    for thread_id, parties in groups.items():
        parties = [p for p in parties if ctx.db.claim_party_rating(p["id"], now)]   # the button may have posted
        if not parties:
            continue
        thread = await find_channel(ctx, thread_id)
        if thread is None:                                 # deleted, archived out of reach, or no access: stop trying
            log.warning("thread %s for %s is gone; no rating prompt (players can use /rate)",
                        thread_id, parties[0]["slot_key"])
        else:
            try:
                await send_rate_prompt(thread, parties)
                sent += 1
            except Exception as e:
                log.exception("could not post the rating prompt for %s", parties[0]["slot_key"])
                if not await retries.add_if_forbidden(          # missing permission: retried every few minutes
                        ctx, e, "rate_prompt", thread_id, guild_id=parties[0]["guild_id"],
                        channel_id=retries.channel_of(thread), payload={"thread_id": str(thread_id),
                                                                        "party_ids": [p["id"] for p in parties]},
                        what=f"post the rate button of {parties[0]['slot_key'][:10]} {parties[0]['slot_key'][11:16]} ET "
                             "(I need Send Messages in Threads)"):
                    for p in parties:                          # anything else: next minute
                        ctx.db.release_party_rating(p["id"])
    return sent
