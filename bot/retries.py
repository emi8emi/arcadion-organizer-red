"""Discord actions that failed because the bot was missing a permission, retried until they work.

A place that gets Discord's "Forbidden" calls `add()` with a kind, a key (the same failure is stored once) and a
payload; the minute loop calls `run_due()`, which re-runs each stored action every `retry_minutes` through its
runner in RUNNERS. A runner returns True (done), None (nothing left to do: the party or thread is gone) or False
(failed for another reason: try again later); a runner that hits a missing permission again either raises Forbidden
or its action calls `add()` again, which counts the attempt. After `retry_days` an action is dropped.

Organizers are told once per server + channel, in the reminder channel, when the first action there fails, and
again when the last one there worked. `/settings retry` runs a server's actions right away.
"""
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

import discord

from .db import parse_iso
from .services import find_channel, joined, server_setting

log = logging.getLogger("raidbot")

RUNNERS = {}            # kind -> async (ctx, payload) -> True | None | False
_COVERED = ContextVar("retries_covered", default=False)


@contextmanager
def covered():
    """Inside this, refusals are not stored: the caller retries the whole thing itself (posting a day re-asks for
    confirmations; the reminder loop tries again every minute). Storing them too would ping players twice."""
    token = _COVERED.set(True)
    try:
        yield
    finally:
        _COVERED.reset(token)


def runner(kind):
    def register(fn):
        RUNNERS[kind] = fn
        return fn
    return register


def payload_of(row):
    return json.loads(row["payload"] or "{}")


def _merge(old, new):
    """Lists are joined (members to add or remove collect over several failures); None next to a list stays None
    (a confirmation request for everyone pending covers any list); anything else is replaced."""
    out = dict(old)
    for k, v in new.items():
        if (v is None and isinstance(out.get(k), list)) or (isinstance(v, list) and k in out and out[k] is None):
            out[k] = None
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        else:
            out[k] = v
    return out


def _wait(ctx):
    return timedelta(minutes=ctx.cfg.get("retry_minutes", 10))


def channel_of(target, fallback=None):
    """The channel a permission is missing in: a thread's parent channel, else the channel itself."""
    if target is None:
        return fallback
    return getattr(target, "parent_id", None) or getattr(target, "id", None) or fallback


async def add(ctx, kind, key, *, guild_id, channel_id, what, payload=None, error=None):
    """Store a failed action (or count one more failure of a stored one). Returns True when it is new. The first
    failure in a server + channel is told to the organizers."""
    if not joined(ctx, guild_id):                     # the bot isn't in that server: nothing to wait for
        return False
    db, now = ctx.db, ctx.now()
    old = db.retry(kind, key)
    merged = _merge(payload_of(old), payload or {}) if old else (payload or {})
    more = old is not None and merged != payload_of(old)      # new work merged in: its retry_days start now
    new = db.add_retry(kind, key, guild_id, channel_id, what, json.dumps(merged, sort_keys=True),
                       str(error or "")[:300] or None, now, now + _wait(ctx), renew=more)
    moved = old is not None and str(old["channel_id"]) != str(channel_id)      # e.g. the panel channel was changed
    if new or moved:
        log.warning("missing permission in channel %s of server %s: could not %s; retrying every %s minutes",
                    channel_id, guild_id, what, ctx.cfg.get("retry_minutes", 10))
        if db.retries_in(guild_id, channel_id) == 1:
            await _tell(ctx, guild_id,
                        f"⚠ I'm missing a permission in <#{channel_id}>: I couldn't {what}. I'll try again every "
                        f"{ctx.cfg.get('retry_minutes', 10)} minutes, or use `/settings retry` once it's fixed.")
    return new


async def add_if_forbidden(ctx, error, kind, key, **kw):
    """`add()` when `error` is a missing permission. Returns True when the action will be retried."""
    if not isinstance(error, discord.Forbidden):
        return False
    if not _COVERED.get():
        await add(ctx, kind, key, error=error, **kw)
    return True


async def run_due(ctx, guild_id=None, force=False):
    """Run the actions that are due (with `force`, all of one server's now). Returns (done, still failing): the
    `what` of each."""
    _load_runners()
    db, now = ctx.db, ctx.now()
    done, failing, worked = [], [], set()
    for row in db.retries_due(now, guild_id, force):
        row = db.retry_by_id(row["id"])                  # an earlier action of this pass may have done or bumped it
        if row is None or not joined(ctx, row["guild_id"]):   # not in that server now: kept for when it's back
            continue
        if now - parse_iso(row["created_utc"]) > timedelta(days=ctx.cfg.get("retry_days", 7)):
            log.warning("giving up on '%s' in channel %s of server %s after %s attempts",
                        row["what"], row["channel_id"], row["guild_id"], row["attempts"])
            db.delete_retry(row["id"])
            continue
        fn = RUNNERS.get(row["kind"])
        if fn is None:
            log.warning("unknown retry kind %s; dropping it", row["kind"])
            db.delete_retry(row["id"])
            continue
        try:
            result = await fn(ctx, payload_of(row))
        except discord.NotFound:
            result = None
        except discord.Forbidden as e:
            await add(ctx, row["kind"], row["key"], guild_id=row["guild_id"], channel_id=row["channel_id"],
                      what=row["what"], error=e)
            failing.append(row["what"])
            continue
        except Exception as e:
            log.exception("retrying '%s' failed", row["what"])
            db.postpone_retry(row["id"], now + _wait(ctx), str(e)[:300])
            failing.append(row["what"])
            continue
        after = db.retry_by_id(row["id"])
        if after is not None and after["attempts"] > row["attempts"]:      # its action was refused again
            failing.append(row["what"])
            continue
        if result is False:
            db.postpone_retry(row["id"], now + _wait(ctx), "failed")
            failing.append(row["what"])
            continue
        db.delete_retry(row["id"])
        if result:
            done.append(row["what"])
            worked.add((row["guild_id"], row["channel_id"]))
    for g, c in sorted(worked, key=str):
        if db.retries_in(g, c) == 0:
            await _tell(ctx, g, f"✅ <#{c}> works again: I finished what was waiting on the permission.")
    return done, failing


def _load_runners():
    """The runners live next to the code they retry; importing those modules registers them."""
    from . import announce_card, confirmations, grid_card, openings, panel, parties, party_edit, posting, run_edit, threads_cleanup  # noqa: F401


async def _tell(ctx, guild_id, text):
    channel = await find_channel(ctx, server_setting(ctx, guild_id, "reminder_channel_id"), warn=False)
    if channel is None:
        return
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except Exception:
        log.warning("could not tell the organizers of server %s: %s", guild_id, text, exc_info=True)
