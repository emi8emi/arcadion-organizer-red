"""Automatic FFLogs lookups: new characters, and the members of a party that just ended.

A job is one character. `register` jobs read the character's recent reports once and score every fight that has a
prog point file (each character request is sent on its own, a few per minute). `party_end` jobs read the reports
of the party's slot window and, once every member is done, work out how far the party got. FFLogs trouble keeps a
job queued and delays it; the reached prog only ever goes up. The reached prog is stored apart from the prog a
player selected, which is never changed here.
"""
import logging
from datetime import timedelta

from . import characters as ch
from . import prog_lookup, progscore
from .db import parse_iso
from .fflogs_api import FFLogsError
from .votes import slot_end

log = logging.getLogger("raidbot")

BACKOFF_FFLOGS = timedelta(minutes=10)


def enabled(ctx):
    return ctx.fflogs is not None and ctx.cfg.get("prog_jobs_enabled", True)


def scoreable_fights(ctx):
    """[(fight row, prog point doc)] for every fight whose prog point file loads and matches its checkpoints."""
    out = []
    for fight in ctx.db.fights():
        try:
            doc = progscore.load_doc(ctx.cfg, fight)
        except progscore.ProgPointError:
            continue
        if progscore.checkpoints_match(ctx.db, fight["id"], doc):
            out.append((fight, doc))
    return out


# ---------------------------------------------------------------- queueing

def enqueue_registration(ctx, char):
    """A character was just verified: queue one lookup for all fights. Returns the job id or None."""
    if not enabled(ctx):
        return None
    return ctx.db.enqueue_prog_job(char["id"], "register", ctx.now(), ctx.now())


def backfill(ctx):
    """Queue a registration lookup for every verified character that has no score yet for some fight (a new fight
    file, or characters verified while this was switched off). Returns how many were queued."""
    if not enabled(ctx):
        return 0
    chars = {}
    for fight, doc in scoreable_fights(ctx):
        for c in ctx.db.characters_missing_scores(fight["id"], doc["encounter_id"]):
            chars[c["id"]] = c
    return sum(1 for c in chars.values() if enqueue_registration(ctx, c))


def party_window(ctx, party):
    margin = timedelta(minutes=ctx.cfg.get("prog_window_margin_minutes", 30))
    return parse_iso(party["start_utc"]) - margin, slot_end(party) + margin


def enqueue_party_end(ctx, party_id):
    """A party ended: queue a lookup for each member's character (the one they brought that day). Returns the count."""
    if not enabled(ctx):
        return 0
    party = ctx.db.party(party_id)
    fight_id = ctx.db.run(party["run_id"])["fight_id"]
    due = ctx.now() + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15))
    queued = 0
    window = party_window(ctx, party)
    members = ctx.db.party_member_characters(party_id)
    for did, char in members.items():
        if char is not None and ctx.db.enqueue_prog_job(char["id"], "party_end", due, ctx.now(), fight_id=fight_id,
                                                        party_id=party_id, window=window):
            queued += 1
    if not queued:                                   # nobody has a verified character: nothing to wait for
        finalize_party(ctx, party_id)
    return queued


# ---------------------------------------------------------------- running

async def run_jobs(ctx):
    """One tick (called every minute). Returns how many jobs were worked on. Stops at the first FFLogs failure."""
    if not enabled(ctx):
        return 0
    done = 0
    for job in ctx.db.due_prog_jobs("party_end", ctx.now(), 8):
        if not await run_job(ctx, job):
            return done
        done += 1
    for job in ctx.db.due_prog_jobs("register", ctx.now(), max(1, ctx.cfg.get("prog_register_per_minute", 1))):
        if not await run_job(ctx, job):
            return done
        done += 1
    return done


async def run_job(ctx, job):
    """Do one job. Returns False when FFLogs failed (the job is delayed and the tick should stop)."""
    char = ctx.db.conn.execute("SELECT * FROM characters WHERE id = ?", (job["character_id"],)).fetchone()
    if char is None:
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "character removed")
        return True
    try:
        char, _ = await ch.refresh(ctx.db, ctx.fflogs, char, ctx.now())
        if job["reason"] == "register":
            await _register(ctx, char)
            ctx.db.finish_prog_job(job["id"], "done", ctx.now())
        else:
            await _party_end(ctx, job, char)
    except FFLogsError as e:
        log.warning("FFLogs job %s delayed: %s", job["id"], e)
        ctx.db.retry_prog_job(job["id"], ctx.now() + BACKOFF_FFLOGS, str(e))
        return False
    except Exception as e:                            # a broken job must not stop the others
        log.exception("FFLogs job %s failed", job["id"])
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), f"{type(e).__name__}: {e}")
    if job["party_id"]:
        finalize_party(ctx, job["party_id"])
    return True


async def _register(ctx, char):
    """One list of the newest reports (all encounters, about 1 point per report), then per fight only the furthest
    pulls are read: a kill if the character was in one, else up to `prog_register_pulls` pulls of the top phase."""
    fights = scoreable_fights(ctx)
    if not fights:
        return
    reports = await prog_lookup.list_reports(ctx, char, ctx.cfg.get("prog_register_scan", 60))
    for fight, doc in fights:
        state, _ = await prog_lookup.lookup_fight(ctx, char, doc, reports, ctx.cfg.get("prog_register_pulls", 30),
                                                  ctx.cfg.get("prog_register_kill_pulls", 5))
        progscore.store_reached(ctx, char, doc, state)


def _window_pulls(state, start, end):
    """{pull key: pull} of the pulls that started inside [start, end]."""
    lo, hi = start.timestamp() * 1000, end.timestamp() * 1000
    return {k: p for k, p in state["pulls"].items() if "reached" in p and lo <= (p.get("at") or 0) <= hi}


async def _party_end(ctx, job, char):
    fight = ctx.db.fight(job["fight_id"])
    doc = progscore.load_doc(ctx.cfg, fight)
    if not progscore.checkpoints_match(ctx.db, fight["id"], doc):
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "checkpoints do not match the prog point file")
        return
    start, end = parse_iso(job["window_start_utc"]), parse_iso(job["window_end_utc"])
    hours = max(1, int((ctx.now() - start).total_seconds() // 3600) + 1)
    state, _ = await progscore.score_character(ctx, char, doc, count=10, hours=hours)
    progscore.store_reached(ctx, char, doc, state)
    if _window_pulls(state, start, end):
        ctx.db.finish_prog_job(job["id"], "done", ctx.now())
        return
    waits = ctx.cfg.get("prog_party_retry_minutes", [120, 720])          # logs not uploaded (yet), or they are private
    if job["attempts"] < len(waits):
        ctx.db.retry_prog_job(job["id"], ctx.now() + timedelta(minutes=waits[job["attempts"]]), "no pulls in the slot yet")
    else:
        ctx.db.finish_prog_job(job["id"], "no_logs", ctx.now())


def finalize_party(ctx, party_id):
    """Store how far the party got: the highest checkpoint that at least two members reached inside the slot window
    (one member is enough when only one has logs). Waits while lookups are still queued and fewer than two members
    have logs; once two do, the members still being retried are given up on. Returns the row, or None while waiting."""
    waiting = ctx.db.queued_prog_jobs_of_party(party_id)
    party = ctx.db.party(party_id)
    if party is None:
        return None
    fight = ctx.db.fight(ctx.db.run(party["run_id"])["fight_id"])
    try:
        doc = progscore.load_doc(ctx.cfg, fight)
    except progscore.ProgPointError:
        return None
    start, end = party_window(ctx, party)
    members = ctx.db.party_member_characters(party_id)
    best = []                                          # each member's highest checkpoint inside the window
    for char in members.values():
        state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"]) if char else None
        reached = [i for p in _window_pulls(state, start, end).values() for i in p["reached"]] if state else []
        if reached:
            best.append(max(reached))
    if waiting and len(best) < 2:
        return None
    for job in waiting:                                # two members have logs: the rest are not worth waiting for
        ctx.db.finish_prog_job(job["id"], "no_logs", ctx.now())
    need = min(2, len(best))
    idx = max((i for i in set(best) if sum(1 for b in best if b >= i) >= need), default=None)
    ctx.db.set_party_fflogs(party_id, "checked" if best else "no_logs", idx, len(best), len(members), ctx.now())
    return ctx.db.party_fflogs(party_id)
