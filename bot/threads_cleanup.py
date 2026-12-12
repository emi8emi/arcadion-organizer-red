"""Deleting party threads some days after the party ended (/settings thread_cleanup_days, 0 = never).

Minute loop step. A party's own thread goes `days` after the party ended (its End button, else its slot's end); an old
shared slot thread (parties posted before per-party threads) goes once every party of the slot is that far past.
A thread that is already gone counts as deleted. Without Manage Threads the delete waits in the retry list
(bot/retries.py: the organizers are told, it is retried every few minutes); any other Discord error is retried next
minute.
"""
import logging
from datetime import timedelta

import discord

from . import retries
from .services import joined
from .votes import cleanup_days, party_end, slot_end

log = logging.getLogger("raidbot")

DONE, GIVEN_UP, RETRY = "done", "given up", "retry"


async def cleanup_threads(ctx, run_id=None, day=None, ignore_age=False):
    """Delete the threads that are due. Returns how many were deleted. `run_id` / `day` limit it to that run (day);
    `ignore_age` (/debug cleanup) deletes as soon as the party ended.

    Each server's setting is read first: servers that keep threads (0 days) are skipped without loading anything,
    and only slots that started at least that many days ago are loaded."""
    if ctx.get_channel is None:
        return 0
    db, now, deleted = ctx.db, ctx.now(), 0

    def wanted(row):
        return (run_id is None or row["run_id"] == run_id) and (day is None or row["slot_key"][:10] == day)

    for guild_id in db.guilds_with_threads():
        if not joined(ctx, guild_id):
            continue
        days = 0 if ignore_age else cleanup_days(db, ctx.cfg, guild_id)
        if not days and not ignore_age:
            continue
        cutoff = now - timedelta(days=days)             # ended (>= started) by then, or it cannot be due
        for p in db.party_threads_to_clean(guild_id, cutoff):
            if not wanted(p) or party_end(p) > cutoff:
                continue
            result = await _delete(ctx, p["thread_id"], guild_id)
            if result != RETRY:
                db.mark_party_thread_deleted(p["id"], now)
                deleted += result == DONE
        for s in db.slot_threads_to_clean(guild_id, cutoff):
            if not wanted(s):
                continue
            ends = [party_end({"start_utc": s["start_utc"], "minutes": s["minutes"], "actual_minutes": s["actual_minutes"],
                               "ended_utc": p["ended_utc"], "started_utc": p["started_utc"]}) for p in db.approved_parties_of_slot(s["id"])]
            if max(ends, default=slot_end(s)) > cutoff:
                continue
            result = await _delete(ctx, s["thread_id"], guild_id)
            if result != RETRY:
                db.mark_slot_thread_deleted(s["id"], now)
                deleted += result == DONE
    return deleted


async def _delete(ctx, thread_id, guild_id):
    thread = None
    try:
        thread = await ctx.get_channel(int(thread_id))
        if thread is None:
            return GIVEN_UP
        await thread.delete()
        return DONE
    except discord.NotFound:
        return GIVEN_UP
    except discord.Forbidden as e:                     # no Manage Threads: retried until the permission is given
        await retries.add(ctx, "delete_thread", thread_id, guild_id=guild_id,
                          channel_id=retries.channel_of(thread, thread_id), payload={"thread_id": str(thread_id)},
                          what="delete old party threads (I need Manage Threads)", error=e)
        return GIVEN_UP
    except Exception:
        log.exception("could not delete thread %s; trying again next minute", thread_id)
        return RETRY


@retries.runner("delete_thread")
async def _retry_delete(ctx, payload):
    thread = await ctx.get_channel(int(payload["thread_id"]))
    if thread is None:
        return None
    await thread.delete()
    return True
