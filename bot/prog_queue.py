"""Automatic FFLogs lookups: new characters, and the members of a party that just ended.

A job is one character. `register` jobs read the character's recent reports once and score every fight that has a
prog point file (each character request is sent on its own, a few per minute). `party_end` jobs read the reports
of the party's slot window and, once every member is done, work out how far the party got. FFLogs trouble keeps a
job queued and delays it; the reached prog only ever goes up. The reached prog is stored apart from the prog a
player selected, which is never changed here.
"""
import asyncio
import logging
from datetime import timedelta

from . import characters as ch
from . import prog_map, progscore
from .db import parse_iso
from .fflogs_api import FFLogsError
from .votes import party_end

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
    """A character was just verified: queue one lookup for all fights. Returns the job id or None.
    A character whose progress is still cached (unlinked less than prog_cache_days ago) costs nothing: the cache
    is linked again and the weekly refresh brings it up to date."""
    if not enabled(ctx):
        return None
    if ctx.db.relink_scan(char["lodestone_id"]):
        prog_map.restore_mirror(ctx, char)             # prog_scores went with the old characters row
        return None
    return ctx.db.enqueue_prog_job(char["id"], "register", ctx.now(), ctx.now())


def queue_refreshes(ctx):
    """Queue an incremental scan for every linked character not scanned for prog_refresh_days. Returns the count."""
    if not enabled(ctx):
        return 0
    cutoff = ctx.now() - timedelta(days=ctx.cfg.get("prog_refresh_days", 7))
    return sum(1 for c in ctx.db.characters_due_refresh(cutoff)
               if ctx.db.enqueue_prog_job(c["id"], "refresh", ctx.now(), ctx.now()))


def purge_cache(ctx):
    """Forget characters nobody has linked for prog_cache_days. Returns how many were forgotten."""
    return ctx.db.purge_unlinked_progress(ctx.now() - timedelta(days=ctx.cfg.get("prog_cache_days", 30)))


async def budget_allows(ctx, share):
    """True while this hour's FFLogs points are under `share` of the limit. A failing probe never blocks."""
    probe = getattr(ctx.fflogs, "rate_limit", None)
    if probe is None:
        return True
    try:
        limit, spent, _ = await probe()
    except FFLogsError:
        return True
    return not limit or spent is None or spent < share * limit


def backfill(ctx):
    """Queue a registration lookup for every verified character with no progress yet on some fight of the map (a
    new prog point file, or characters verified while this was switched off). Returns how many were queued."""
    if not enabled(ctx):
        return 0
    chars = {}
    for target in prog_map.load_targets(ctx):
        for c in ctx.db.characters_missing_progress(target.fight_id):
            chars[c["id"]] = c
    return sum(1 for c in chars.values() if ctx.db.enqueue_prog_job(c["id"], "register", ctx.now(), ctx.now()))


def _real_start(party):
    return parse_iso(party["started_utc"] or party["start_utc"])


def _real_end(party):
    done = party["finished_utc"] or party["ended_utc"]
    return parse_iso(done) if done else party_end(party)


def party_window(ctx, party):
    """Where FFLogs is searched for a party's logs.

    From the earlier of the slot's start and "We started" (a late press must not lose the first pulls) to when it
    really ended ("We actually finished", else its end), plus a margin on both sides. The margins stop at a
    neighbouring party with a player in common (its end before, its start after), so back-to-back parties don't take
    each other's pulls; the party's own time is never cut."""
    margin = timedelta(minutes=ctx.cfg.get("prog_window_margin_minutes", 30))
    slot_start = parse_iso(party["start_utc"])
    start = min(slot_start, _real_start(party))
    end = _real_end(party)
    lo, hi = start - margin, end + margin
    for other in ctx.db.parties_sharing_members(party["id"], slot_start - timedelta(hours=12),
                                                slot_start + timedelta(hours=12)):
        if parse_iso(other["start_utc"]) < slot_start:
            lo = max(lo, min(_real_end(other), _real_start(party)))
        else:
            hi = min(hi, max(_real_start(other), end))
    return lo, hi


def party_finished(ctx, party_id):
    """The party recorded its real end: queued lookups search the new window; finished ones are queued again."""
    if not enabled(ctx):
        return 0
    party = ctx.db.party(party_id)
    due = ctx.now() + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15))
    widened = ctx.db.widen_party_jobs(party_id, *party_window(ctx, party), due)
    queued = _queue_members(ctx, party)                  # members whose lookup already ran (waiting ones are skipped)
    if not widened and not queued:
        finalize_party(ctx, party_id)
    return queued


def enqueue_party_end(ctx, party_id):
    """A party ended: queue a lookup for each member's character (the one they brought that day). Returns the count."""
    if not enabled(ctx):
        return 0
    queued = _queue_members(ctx, ctx.db.party(party_id))
    if not queued:                                   # nobody has a verified character: nothing to wait for
        finalize_party(ctx, party_id)
    return queued


def _queue_members(ctx, party):
    party_id = party["id"]
    fight_id = ctx.db.run(party["run_id"])["fight_id"]
    due = ctx.now() + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15))
    queued = 0
    window = party_window(ctx, party)
    members = ctx.db.party_member_characters(party_id)
    for did, char in members.items():
        if char is not None and ctx.db.enqueue_prog_job(char["id"], "party_end", due, ctx.now(), fight_id=fight_id,
                                                        party_id=party_id, window=window):
            queued += 1
    return queued


# ---------------------------------------------------------------- running

async def run_jobs(ctx):
    """One tick (called every minute). Returns how many jobs were worked on. Stops at the first FFLogs failure."""
    if not enabled(ctx):
        return 0
    try:
        await post_notices(ctx)                       # results stored since the last minute
    except Exception:
        log.exception("posting FFLogs results failed")
    done = 0
    party_jobs = ctx.db.due_prog_jobs("party_end", ctx.now(), 8)
    if party_jobs and await budget_allows(ctx, ctx.cfg.get("prog_party_budget_share", 0.9)):
        for job in party_jobs:
            if not await run_job(ctx, job):
                return done
            done += 1
    per_minute = max(1, ctx.cfg.get("prog_register_per_minute", 1))
    scans = (ctx.db.due_prog_jobs("register", ctx.now(), per_minute)
             or ctx.db.due_prog_jobs("refresh", ctx.now(), per_minute))
    if scans and await budget_allows(ctx, ctx.cfg.get("prog_register_budget_share", 0.5)):
        for job in scans:
            if not await run_job(ctx, job):
                return done
            done += 1
    return done


async def run_job(ctx, job):
    """Do one job. Returns False when FFLogs failed (the job is delayed and the tick should stop)."""
    job = ctx.db.prog_job(job["id"])                   # fresh: given up on, or its window widened, since it was listed
    if job is None or job["status"] != "queued":
        return True
    char = ctx.db.conn.execute("SELECT * FROM characters WHERE id = ?", (job["character_id"],)).fetchone()
    if char is None:
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "character removed")
        return True
    try:
        char, _ = await ch.refresh(ctx.db, ctx.fflogs, char, ctx.now())
        if job["reason"] in ("register", "refresh"):
            await _scan(ctx, char, incremental=job["reason"] == "refresh")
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


async def _scan(ctx, char, incremental):
    """The prog map scan (bot/prog_map.py): kills first, then only the reports of fights not cleared yet."""
    res = await prog_map.scan_character(ctx, char, persist=True, incremental=incremental)
    log.info("FFLogs scan of %s: %.1f points %s", char["name"], res.points, dict(res.by_kind))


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
    if job["report_code"]:                             # a log an organizer gave by hand: read only that report
        state, _ = await progscore.score_character(ctx, char, doc, codes=[job["report_code"]])
    else:
        hours = max(1, int((ctx.now() - start).total_seconds() // 3600) + 1)
        state, _ = await progscore.score_character(ctx, char, doc, count=10, hours=hours)
    row, _ = progscore.store_reached(ctx, char, doc, state)
    if row is not None and row["confirmed_idx"] is not None:              # keep the prog map in step
        ctx.db.upsert_progress(char["lodestone_id"], fight["id"], {"checkpoint_idx": row["confirmed_idx"]}, ctx.now())
    if _window_pulls(state, start, end):
        ctx.db.finish_prog_job(job["id"], "done", ctx.now())
        return
    waits = ctx.cfg.get("prog_party_retry_minutes", [120, 720])          # logs not uploaded (yet), or they are private
    if job["attempts"] < len(waits) and not job["report_code"]:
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
    if any(job["attempts"] == 0 for job in waiting):  # a first lookup (or one after a real end) is still to run
        return None
    if waiting and len(best) < 2:
        return None
    for job in waiting:                                # two members have logs: the retries are not worth waiting for
        ctx.db.finish_prog_job(job["id"], "no_logs", ctx.now())
    need = min(2, len(best))
    idx = max((i for i in set(best) if sum(1 for b in best if b >= i) >= need), default=None)
    ctx.db.set_party_fflogs(party_id, "checked" if best else "no_logs", idx, len(best), len(members), ctx.now())
    row = ctx.db.party_fflogs(party_id)
    if row["manual_check"] == "checking":              # a hand-given log was read: did it give the party a result?
        ctx.db.set_party_fflogs_manual_check(party_id, "ok" if best else "unconfirmed")
        row = ctx.db.party_fflogs(party_id)
    return row


async def check_report(ctx, party_id, code):
    """Check a log an organizer gave for a party (one FFLogs call): it opens, has pulls of the run's fight during the
    party's window. Returns (problem text or None, the members' characters that are in those pulls)."""
    from .prog_scorer import PLAYER_META_QUERY, resolve_encounter
    party = ctx.db.party(party_id)
    fight = ctx.db.fight(ctx.db.run(party["run_id"])["fight_id"])
    try:
        doc = progscore.load_doc(ctx.cfg, fight)
        meta = (await asyncio.wait_for(ctx.fflogs.query(PLAYER_META_QUERY % "", {"code": code}), 10))
        meta = meta["reportData"]["report"]
    except progscore.ProgPointError:
        return f"I can't read logs of {fight['name']} (its prog point file has no FFLogs data).", []
    except Exception as e:
        log.info("could not open report %s: %s", code, e)
        meta = None
    if not meta:
        return "I couldn't open that report: it is private, deleted, or the link is wrong.", []
    enc = resolve_encounter(doc, None)
    fights = [f for f in meta.get("fights") or [] if f.get("encounterID") == enc]
    if not fights:
        return f"That report has no pulls of {fight['name']}.", []
    lo, hi = party_window(ctx, party)
    at = lambda f: (meta.get("startTime") or 0) + (f.get("startTime") or 0)            # noqa: E731
    inside = [f for f in fights if lo.timestamp() * 1000 <= at(f) <= hi.timestamp() * 1000]
    if not inside:
        return (f"Its pulls of {fight['name']} are not during this party (between <t:{int(lo.timestamp())}:f> and "
                f"<t:{int(hi.timestamp())}:t>)."), []
    ids = {i for f in inside for i in f.get("friendlyPlayers") or []}
    names = {a["name"].lower() for a in meta["masterData"]["actors"] if a.get("type") == "Player" and a["id"] in ids}
    present = [c for c in ctx.db.party_member_characters(party_id).values() if c and c["name"].lower() in names]
    return None, present


def queue_report(ctx, party_id, code, chars):
    """Read a hand-given report for these members now. Returns how many lookups were queued."""
    party = ctx.db.party(party_id)
    fight_id = ctx.db.run(party["run_id"])["fight_id"]
    window = party_window(ctx, party)
    return sum(1 for c in chars if ctx.db.enqueue_prog_job(c["id"], "party_end", ctx.now(), ctx.now(),
                                                             fight_id=fight_id, party_id=party_id, window=window,
                                                             report_code=code))


# ---------------------------------------------------------------- telling the organizers

def _report_codes(ctx, party_id):
    """The FFLogs reports with the party's pulls (inside its window), most pulls first."""
    party = ctx.db.party(party_id)
    fight = ctx.db.fight(ctx.db.run(party["run_id"])["fight_id"])
    try:
        doc = progscore.load_doc(ctx.cfg, fight)
    except progscore.ProgPointError:
        return []
    start, end = party_window(ctx, party)
    counts = {}
    for char in ctx.db.party_member_characters(party_id).values():
        state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"]) if char else None
        for key in (_window_pulls(state, start, end) if state else {}):
            code = key.split("#")[0]
            counts[code] = counts.get(code, 0) + 1
    return sorted(counts, key=lambda c: -counts[c])


def notice_text(ctx, party_id):
    """The organizers' message about a party's FFLogs result, with who checked it or added a log by hand."""
    from .services import day_label
    party, row = ctx.db.party(party_id), ctx.db.party_fflogs(party_id)
    run = ctx.db.run(party["run_id"])
    what = (f"**{run['name']}** party {party['party_index'] + 1}, {day_label(party['slot_key'][:10])} "
            f"{party['slot_key'][11:16]} ET")
    again = " (searched again after 🏁 We actually finished)" if party["finished_utc"] else ""
    if row["status"] == "checked":
        points = {c["idx"]: c["name"] for c in ctx.db.checkpoints(run["fight_id"])}
        reached = points.get(row["reached_idx"], f"checkpoint {row['reached_idx']}")
        links = " · ".join(f"<https://www.fflogs.com/reports/{c}>" for c in _report_codes(ctx, party_id)[:5])
        lines = [f"📜 FFLogs for {what}{again}: reached **{reached}** ({row['members_checked']}/{row['members_total']} "
                 "members with logs). Is that right?", f"Logs: {links or 'none'}"]
    else:
        lines = [f"🔎 FFLogs found no logs for {what}{again} ({row['members_total']} members; logs may be private, "
                 "not uploaded, or nobody has a linked character). Add a log link if you have one."]
    thread = party["thread_id"] or party["slot_thread_id"]
    if thread:
        lines.append(f"Thread: <#{thread}>")
    if row["verdict"]:
        mark = "✅ Confirmed" if row["verdict"] == "correct" else "❌ Marked wrong"
        lines.append(f"{mark} by <@{row['verdict_by']}>")
    if row["manual_link"]:
        state = {"checking": " (being read now)", "ok": " (read; the result above includes it)",
                 "unconfirmed": " (unconfirmed: none of the party's linked characters are in it)"}
        lines.append(f"📎 Log added by hand by <@{row['manual_by']}>: <{row['manual_link']}>"
                     f"{state.get(row['manual_check'], '')}")
    return "\n".join(lines)[:1990]


async def post_notices(ctx):
    """Post each new FFLogs result to its server's organizers' channel (no pings: it is not urgent). A server without
    a usable channel just doesn't get it. Returns how many were posted."""
    import discord
    from .fflogs_views import notice_view
    from .services import find_channel, server_setting
    posted = 0
    for r in ctx.db.party_fflogs_to_post():
        party = ctx.db.party(r["party_id"])
        ctx.db.mark_party_fflogs_posted(r["party_id"], ctx.now())        # once, even when the post fails
        if party is None:
            continue
        guild_id = ctx.db.run(party["run_id"])["guild_id"]
        channel = await find_channel(ctx, server_setting(ctx, guild_id, "reminder_channel_id"), warn=False)
        if channel is None:
            continue
        try:
            await channel.send(notice_text(ctx, r["party_id"]), view=notice_view(ctx.db.party_fflogs(r["party_id"])),
                               allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            posted += 1
        except Exception:
            log.warning("could not post the FFLogs result of party %s", r["party_id"], exc_info=True)
    return posted
