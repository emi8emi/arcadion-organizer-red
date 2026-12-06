"""Testing helpers behind /debug (organizers, DEBUG_COMMANDS=1): make parties around one real member, clear a day,
delete ended parties' threads now. Each returns lines for the organizer; nothing here runs outside /debug.

The other seats are the seed fakes (bot/seed.py, ids above 9e18), confirmed at once so only the real member is asked;
`uv run python -m bot.seed --remove` deletes them and everything they touched.
"""
import logging

from . import confirmations as cf
from .config import ROLE_LABELS, role_label
from .db import split_roles
from .posting import post_day_parties
from .seed import fake_id, fake_roles
from .services import find_channel, server_setting
from .threads_cleanup import cleanup_threads

log = logging.getLogger("raidbot")


async def make_parties(ctx, run, day, member_id, member_name, *, count=1, role=None, time=None, target=0,
                       actor_id=None):
    """`count` approved parties on `day`, one per slot from `time` (HH:MM, default the day's first slot), each with
    the member as `role` and seven confirmed fakes, posted in their threads like an approved draft."""
    db, now, member_id = ctx.db, ctx.now(), str(member_id)
    slots = db.slots_on(run["id"], day)
    if time:
        slots = [s for s in slots if s["slot_key"][11:16] >= time]
        if not slots or slots[0]["slot_key"][11:16] != time:
            return [f"There is no slot at {time} on {day}."]
    if not slots:
        return [f"{day} has no slots in **{run['name']}**."]
    if count > len(slots):
        return [f"Only {len(slots)} slot(s) from there on {day}: the member can sit in one party per slot."]
    player = db.get_player(member_id)
    if role is None:
        mine = split_roles(player["roles"]) if player else []
        role = mine[0] if mine else "melee"
    if player is None:
        db.upsert_player(member_id, member_name, roles=[role], now=now)
    fakes = []
    for i, r in enumerate(fake_roles(ctx.cfg["party"], role, sum(ctx.cfg["party"].values()) - 1), start=1):
        fakes.append((fake_id(i), r))
        db.upsert_player(fake_id(i), f"Test {ROLE_LABELS[r]} {i}", roles=[r], now=now)
    made = []
    for slot in slots[:count]:
        pid = db.create_manual_party(slot["id"], actor_id or member_id, now, target)
        db.add_party_members(pid, [(member_id, role), *fakes])
        for did, _ in fakes:
            cf.answer(db, run["id"], slot["id"], did, "confirmed", now)
        made.append(slot["slot_key"][11:16])
    lines = [f"Created {count} parties on {day} ({', '.join(made)}) with <@{member_id}> as {role_label(role)} and "
             "7 test players (already confirmed)."]
    channel = await find_channel(ctx, server_setting(ctx, run["guild_id"], "parties_channel_id"))
    if channel is None:
        return lines + ["⚠ No parties channel (/settings set), so they were not posted."]
    posted, errors = await post_day_parties(ctx, run, day, channel)
    lines.append(f"Posted {posted} in their threads.")
    return lines + [f"⚠ {e}" for e in errors[:5]]


async def clear_day(ctx, run, day):
    """Delete every party of the day (drafts too) with its thread, confirmations and confirmation messages."""
    db = ctx.db
    parties = db.day_parties(run["id"], day)
    threads = {p["thread_id"] for p in parties if p["thread_id"]} | {p["slot_thread_id"] for p in parties
                                                                    if p["slot_thread_id"]}
    prompts = [r for s in db.slots_on(run["id"], day) for r in cf.prompt_rows(db, s["id"]).values()
               if r["kind"] == "draft"]
    for row in prompts:                               # draft prompts live in the parties channel, not in a thread
        await cf._forget(ctx, row)
    gone, problems = 0, []
    for thread_id in threads:
        thread = await find_channel(ctx, thread_id, warn=False)
        if thread is None:
            continue
        try:
            await thread.delete()
            gone += 1
        except Exception as e:
            log.exception("could not delete thread %s", thread_id)
            problems.append(f"⚠ Could not delete <#{thread_id}> ({e}). I need Manage Threads.")
    n = db.clear_day_parties(run["id"], day)
    return [f"Deleted {n} parties of {day} in **{run['name']}** and {gone} thread(s). "
            "Re-import or /debug parties to start again."] + problems


async def cleanup_now(ctx, run, day=None):
    """Delete now the threads of ended parties (the run's, or one day's), ignoring thread_cleanup_days."""
    n = await cleanup_threads(ctx, run_id=run["id"], day=day, ignore_age=True)
    return [f"Deleted {n} thread(s) of ended parties" + (f" on {day}" if day else "") + f" in **{run['name']}**. "
            "Parties that have not ended keep theirs (/debug complete ends them)."]
