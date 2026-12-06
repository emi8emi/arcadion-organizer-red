"""Deleting party threads some days after the party ended (/settings thread_cleanup_days, 0 = never).

Minute loop step. A party's own thread goes `days` after the party ended (its End button, else its slot's end); an old
shared slot thread (parties posted before per-party threads) goes once every party of the slot is that far past.
A thread that is already gone counts as deleted. Without Manage Threads the thread is left alone for good and the
organizers are told once per server per bot run; any other Discord error is retried next minute.
"""
import logging
from datetime import timedelta

import discord

from .services import find_channel, server_setting
from .votes import cleanup_days, party_end, slot_end

log = logging.getLogger("raidbot")

TOLD = set()                    # servers whose organizers were told about the missing permission (this bot run)
DONE, GIVEN_UP, RETRY = "done", "given up", "retry"


async def cleanup_threads(ctx, run_id=None, day=None, ignore_age=False):
    """Delete the threads that are due. Returns how many were deleted. `run_id` / `day` limit it to that run (day);
    `ignore_age` (/debug cleanup) deletes as soon as the party ended."""
    if ctx.get_channel is None:
        return 0
    db, now, deleted = ctx.db, ctx.now(), 0
    days_of = {}

    def due(guild_id, ended):
        if ignore_age:
            return ended <= now
        if guild_id not in days_of:
            days_of[guild_id] = cleanup_days(db, ctx.cfg, guild_id)
        days = days_of[guild_id]
        return bool(days) and ended + timedelta(days=days) <= now

    def wanted(row):
        return (run_id is None or row["run_id"] == run_id) and (day is None or row["slot_key"][:10] == day)

    for p in db.party_threads_to_clean():
        if not wanted(p) or not due(p["guild_id"], party_end(p)):
            continue
        result = await _delete(ctx, p["thread_id"], p["guild_id"])
        if result != RETRY:
            db.mark_party_thread_deleted(p["id"], now)
            deleted += result == DONE
    for s in db.slot_threads_to_clean():
        if not wanted(s):
            continue
        ends = [party_end({"start_utc": s["start_utc"], "minutes": s["minutes"], "actual_minutes": s["actual_minutes"],
                           "ended_utc": p["ended_utc"]}) for p in db.approved_parties_of_slot(s["id"])]
        if not due(s["guild_id"], max(ends, default=slot_end(s))):
            continue
        result = await _delete(ctx, s["thread_id"], s["guild_id"])
        if result != RETRY:
            db.mark_slot_thread_deleted(s["id"], now)
            deleted += result == DONE
    return deleted


async def _delete(ctx, thread_id, guild_id):
    try:
        thread = await ctx.get_channel(int(thread_id))
        if thread is None:
            return GIVEN_UP
        await thread.delete()
        return DONE
    except discord.NotFound:
        return GIVEN_UP
    except discord.Forbidden:
        await _tell(ctx, guild_id)
        return GIVEN_UP
    except Exception:
        log.exception("could not delete thread %s; trying again next minute", thread_id)
        return RETRY


async def _tell(ctx, guild_id):
    if guild_id in TOLD:
        return
    TOLD.add(guild_id)
    log.warning("no permission to delete party threads in server %s", guild_id)
    channel = await find_channel(ctx, server_setting(ctx, guild_id, "reminder_channel_id"))
    if channel is None:
        return
    try:
        await channel.send("I could not delete an old party thread: I need **Manage Threads** in the parties channel. "
                           "I left it in place; give me that permission so I can clean up the next ones.")
    except Exception:
        log.exception("could not tell the organizers about the thread cleanup permission")
