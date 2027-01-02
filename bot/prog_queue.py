"""Automatic FFLogs lookups: new characters, and parties that just ended.

`register` / `refresh` jobs are one character: they read the character's recent reports and score every fight that
has a prog point file (a few per minute). A `party_end` job is one search for a party: it lists the reports of the
member FFLogs found most often before (then the next member, then, if this hour's budget can spare it, the members'
other characters) until a report has the party's pulls, and scores every member from that report. Nothing found
waits for uploads (prog_party_retry_minutes) and is then marked as no logs. FFLogs trouble delays the job, longer
each time, and gives up after prog_job_max_errors. Hand-given logs are one job per member, reading only that report.
The reached prog only ever goes up, and is stored apart from the prog a player selected, which is never changed here.
"""
import asyncio
import json
import logging
from datetime import timedelta

from . import characters as ch
from . import cleanup_passes, prog_map, progpoints, progscore, trust_records
from .db import parse_iso
from .prog_scorer import _flat
from .fflogs_api import FFLogsError
from .votes import party_end

log = logging.getLogger("raidbot")

BACKOFF_FFLOGS = timedelta(minutes=10)
MAYBE_MIN = 2                                 # known players a too-small log needs to be asked about
RATE_LIMIT_WAIT = timedelta(minutes=15)       # FFLogs points come back over the hour
GOING_WAIT = timedelta(minutes=10)            # a live log's last pull is still going when the party is searched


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
    is linked again and the next recheck (signup, prog point change) brings it up to date."""
    if not enabled(ctx):
        return None
    if ctx.db.relink_scan(char["lodestone_id"]):
        prog_map.restore_mirror(ctx, char)             # prog_scores went with the old characters row
        return None
    return ctx.db.enqueue_prog_job(char["id"], "register", ctx.now(), ctx.now())


def queue_refreshes(ctx):
    """Queue an incremental scan for every linked character not scanned for prog_refresh_days. Returns the count.
    Off by default (0): players are rechecked when they sign up, and when a prog point file changes."""
    days = ctx.cfg.get("prog_refresh_days") or 0
    if not enabled(ctx) or days <= 0:
        return 0
    cutoff = ctx.now() - timedelta(days=days)
    return sum(1 for c in ctx.db.characters_due_refresh(cutoff)
               if ctx.db.enqueue_prog_job(c["id"], "refresh", ctx.now(), ctx.now()))


def queue_signup_rechecks(ctx, fight_ids=None, source="debug"):
    """Queue an FFLogs recheck for everyone signed up to an open run (of `fight_ids`, default every fight) whose stored
    prog is stale: old, or scored with older prog points. Returns [(discord id, character name, reason)] queued.
    prog_check.recheck_plan's guards keep a player who was just looked at from being asked about again."""
    from .prog_check import queue_rechecks
    if not enabled(ctx):
        return []
    fights, queued = {}, []
    rows = [r for r in ctx.db.signed_up_players() if fight_ids is None or r["fight_id"] in fight_ids]
    for row in rows:
        fight = fights.get(row["fight_id"]) or fights.setdefault(row["fight_id"], ctx.db.fight(row["fight_id"]))
        queued += [(row["discord_id"], name, reason)
                   for name, reason in queue_rechecks(ctx, row["discord_id"], fight, source=source).items()]
    ctx.signup_recheck_players = len({r["discord_id"] for r in rows})
    log.info("signup recheck (%s): %d signed-up player(s) looked at, %d character(s) queued",
             source, ctx.signup_recheck_players, len(queued))
    return queued


def watch_prog_points(ctx):
    """Called every minute. The bot reads prog point files from disk whenever it scores, so an edit takes effect
    without a restart: when a fight's file changes (its fingerprint), recheck everyone signed up to an open run of
    it. The first call (the bot just started, and files usually change while it is down) rechecks every fight.
    Returns what queue_signup_rechecks queued."""
    seen = getattr(ctx, "prog_points_seen", None)
    now = {}
    for fight in ctx.db.fights():
        try:
            path = progscore.points_path(ctx.cfg, fight)
            stamp = path.stat().st_mtime_ns
            old = (seen or {}).get(fight["id"])
            now[fight["id"]] = old if old and old[0] == stamp else (stamp, progpoints.fingerprint(progscore.load_doc(ctx.cfg, fight)))
        except (OSError, progscore.ProgPointError):
            continue                                       # no file, or a broken one (the sync logs that)
    ctx.prog_points_seen = now
    if seen is None:
        return queue_signup_rechecks(ctx, source="bot start") if ctx.db.signed_up_players() else []
    changed = {fid for fid, (_, fp) in now.items() if fid in seen and seen[fid][1] != fp}
    for fid in changed:
        f = ctx.db.fight(fid)
        log.info("prog points of %s changed", f["short_name"] or f["name"])
        try:                                               # the stored checkpoints follow the file without a restart
            path = progscore.points_path(ctx.cfg, f)
            progscore.sync_fight(ctx.db, progscore.with_clear(progpoints.load_points(path)), path.stem)
        except (OSError, progscore.ProgPointError):
            log.exception("syncing the edited prog points of %s failed", f["short_name"] or f["name"])
    return queue_signup_rechecks(ctx, changed, source="prog points changed") if changed else []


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
    really ended ("Ended now", else its end), plus a margin on both sides. The margins stop at a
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
    """The party recorded its real end: a waiting search looks in the new window; a finished one runs again."""
    if not enabled(ctx):
        return 0
    party = ctx.db.party(party_id)
    due = ctx.now() + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15))
    widened = ctx.db.widen_party_jobs(party_id, *party_window(ctx, party), due)
    queued = _queue_search(ctx, party)
    if not widened and not queued:
        finalize_party(ctx, party_id)
    return queued


def enqueue_party_end(ctx, party_id):
    """A party ended: queue its FFLogs search. Returns 1, or 0 when nobody has a character to look for (the party
    is then recorded as having no logs straight away)."""
    if not enabled(ctx):
        return 0
    queued = _queue_search(ctx, ctx.db.party(party_id))
    if not queued:
        finalize_party(ctx, party_id)
    return queued


def _queue_search(ctx, party):
    party_id = party["id"]
    if any(j["report_code"] is None for j in ctx.db.queued_prog_jobs_of_party(party_id)):
        return 0                                       # already waiting
    lead = next(iter(_candidates(ctx, party_id) + _alts(ctx, party_id)), None)
    if lead is None:
        return 0
    fight_id = ctx.db.run(party["run_id"])["fight_id"]
    due = ctx.now() + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15))
    queued = ctx.db.enqueue_prog_job(lead["id"], "party_end", due, ctx.now(), fight_id=fight_id, party_id=party_id,
                                     window=party_window(ctx, party))
    if queued:
        log.info("party-end search of %s: queued, due %s UTC", _party_label(ctx, party), due.strftime("%H:%M"))
    return int(bool(queued))


def _candidates(ctx, party_id):
    """The characters the members brought, the one FFLogs found most often first (an unknown one counts as even)."""
    chars = [c for c in ctx.db.party_member_characters(party_id).values() if c is not None]
    stats = ctx.db.fflogs_find_stats([c["lodestone_id"] for c in chars])

    def rank(c):
        tried, found = stats.get(c["lodestone_id"], (0, 0))
        return (-(found + 1) / (tried + 2), c["fflogs_id"] is None, c["id"])
    return sorted(chars, key=rank)


def _alts(ctx, party_id):
    """The members' other characters, in the same order."""
    brought = {c["id"] for c in ctx.db.party_member_characters(party_id).values() if c is not None}
    chars = [c for m in ctx.db.party_members(party_id) for c in ch.list_characters(ctx.db, m["discord_id"])
             if c["id"] not in brought]
    stats = ctx.db.fflogs_find_stats([c["lodestone_id"] for c in chars])
    return sorted(chars, key=lambda c: (-(stats.get(c["lodestone_id"], (0, 0))[1] + 1)
                                        / (stats.get(c["lodestone_id"], (0, 0))[0] + 2), c["id"]))


def _pf_candidates(ctx, party_id):
    """The party's Party Finder seats that name a character, shaped like a character row (id None: not the bot's)."""
    return [{"id": None, "name": s["char_name"], "world": s["char_world"], "fflogs_id": None,
             "lodestone_id": s["lodestone_id"]} for s in ctx.db.party_pf(party_id) if s["char_name"]]


async def _alts_allowed(ctx, party_id):
    """Alts cost extra lookups: try them only while this hour's party budget still covers every party waiting to be
    searched (prog_party_search_points each, a rough figure) on top of this one."""
    probe = getattr(ctx.fflogs, "rate_limit", None)
    if probe is None:
        return True
    try:
        limit, spent, _ = await probe()
    except FFLogsError:
        return False
    if not limit or spent is None:
        return True
    left = ctx.cfg.get("prog_party_budget_share", 0.9) * limit - spent
    need = (ctx.db.queued_party_searches(but=party_id) + 1) * ctx.cfg.get("prog_party_search_points", 30)
    return left >= need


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
    char = ctx.db.character(job["character_id"])
    if char is None:
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "character removed")
        return True
    try:
        if job["reason"] in ("register", "refresh"):
            char, _ = await ch.refresh(ctx.db, ctx.fflogs, char, ctx.now())
            await _scan(ctx, char, incremental=job["reason"] == "refresh")
            ctx.db.finish_prog_job(job["id"], "done", ctx.now())
        elif job["report_code"]:
            char, _ = await ch.refresh(ctx.db, ctx.fflogs, char, ctx.now())
            await _read_report(ctx, job, char)
        else:
            await _search_party(ctx, job)
    except FFLogsError as e:
        if e.rate_limited:                            # the hourly budget is spent: wait, it isn't a failure
            log.warning("FFLogs job %s waits for the rate limit: %s", job["id"], e)
            ctx.db.retry_prog_job(job["id"], ctx.now() + RATE_LIMIT_WAIT, str(e), failed=True, counted=False)
            return False
        errors = (job["errors"] or 0) + 1
        if errors >= ctx.cfg.get("prog_job_max_errors", 12):
            log.warning("FFLogs job %s given up after %d failures: %s", job["id"], errors, e)
            ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), f"FFLogs kept failing: {e}")
            _finalize(ctx, job["party_id"])
            return False
        log.warning("FFLogs job %s delayed: %s", job["id"], e)
        wait = min(BACKOFF_FFLOGS * errors, timedelta(hours=2))               # longer each time
        ctx.db.retry_prog_job(job["id"], ctx.now() + wait, str(e), failed=True)
        return False
    except Exception as e:                            # a broken job must not stop the others
        log.exception("FFLogs job %s failed", job["id"])
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), f"{type(e).__name__}: {e}")
    _finalize(ctx, job["party_id"])
    return True


def _finalize(ctx, party_id):
    """finalize_party for a job's party; a broken party (its event deleted meanwhile) is logged, not raised, so the
    rest of the tick still runs."""
    if not party_id:
        return
    try:
        finalize_party(ctx, party_id)
    except Exception:
        log.exception("finalizing the FFLogs check of party %s failed", party_id)


async def _scan(ctx, char, incremental):
    """The prog map scan (bot/prog_map.py): kills first, then only the reports of fights not cleared yet."""
    res = await prog_map.scan_character(ctx, char, persist=True, incremental=incremental)
    log.info("FFLogs scan of %s: %.1f points %s", char["name"], res.points, dict(res.by_kind))


def _window_pulls(state, start, end):
    """{pull key: pull} of the pulls that started inside [start, end]."""
    lo, hi = start.timestamp() * 1000, end.timestamp() * 1000
    return {k: p for k, p in state["pulls"].items() if "reached" in p and lo <= (p.get("at") or 0) <= hi}


def _doc_of(ctx, job):
    """The fight's prog point file, or None (the job is then failed) when it no longer matches the checkpoints."""
    fight = ctx.db.fight(job["fight_id"])
    doc = progscore.load_doc(ctx.cfg, fight)
    if not progscore.checkpoints_match(ctx.db, fight["id"], doc):
        ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "checkpoints do not match the prog point file")
        return None
    return doc


async def _score(ctx, char, doc, fight_id, codes):
    """Score these reports for a character and keep reached prog, the prog map and cleanup passes in step."""
    state = await progscore.score_reports(ctx, char, doc, fight_id, codes)
    row, _ = progscore.store_reached(ctx, char, doc, state)
    if row is not None and row["confirmed_idx"] is not None:              # keep the prog map in step
        ctx.db.upsert_progress(char["lodestone_id"], fight_id, {"checkpoint_idx": row["confirmed_idx"]}, ctx.now())
    if char["lodestone_id"]:                                              # scored pulls past cleanup points
        ctx.db.save_cleanup_passes(char["lodestone_id"], fight_id, cleanup_passes.with_times(
            cleanup_passes.from_state(doc, state), state), None,
                                   full=False)
    trust_records.save_scored(ctx, char, doc, fight_id, state)
    return state


async def _read_report(ctx, job, char):
    """A log an organizer gave by hand: read only that report for this member."""
    doc = _doc_of(ctx, job)
    if doc is None:
        return
    start, end = parse_iso(job["window_start_utc"]), parse_iso(job["window_end_utc"])
    state = await _score(ctx, char, doc, job["fight_id"], [job["report_code"]])
    ctx.db.finish_prog_job(job["id"], "done" if _window_pulls(state, start, end) else "no_logs", ctx.now())


def _encounters(ctx, fight_id, doc):
    """Every FFLogs encounter id of the fight (all parts of a split fight)."""
    from .prog_scorer import resolve_encounter
    target = next((t for t in prog_map.load_targets(ctx) if t.fight_id == fight_id), None)
    return set(target.ids) if target else {resolve_encounter(doc, None)}


async def report_players(ctx, code, encounters, start, end):
    """({(name, world) in lower case: name as written}, [start ms]): the players in the report's pulls of these
    encounters that started inside [start, end], and the ones of those pulls that are still going (a live log). One
    FFLogs call."""
    from .prog_scorer import PLAYER_META_QUERY, still_going
    meta = ((await ctx.fflogs.query(PLAYER_META_QUERY % " server", {"code": code})) or {}).get("reportData") or {}
    meta = meta.get("report")
    if not meta:
        return {}, []
    lo, hi = start.timestamp() * 1000, end.timestamp() * 1000
    at = lambda f: (meta.get("startTime") or 0) + (f.get("startTime") or 0)            # noqa: E731
    fights = [f for f in meta.get("fights") or [] if f.get("encounterID") in encounters and lo <= at(f) <= hi]
    ids = {i for f in fights for i in f.get("friendlyPlayers") or []}
    players = {(a["name"].lower(), _flat(a.get("server"))): a["name"]
               for a in (meta.get("masterData") or {}).get("actors") or []
               if a.get("type") == "Player" and a["id"] in ids}
    now = ctx.now().timestamp() * 1000
    return players, [at(f) for f in fights if still_going(meta.get("startTime"), f, now)]


def _key(name, world):
    return ((name or "").lower(), _flat(world))


def _has(players, name, world):
    """Whether this character is among `players`; a player FFLogs gives no world for matches by name (as the scorer
    does)."""
    n, w = _key(name, world)
    return (n, w) in players or (n, "") in players


def _pf_seats(ctx, party_id):
    """The party's PF seats that name a character who isn't one of the members' own characters (counted once)."""
    own = {_key(c["name"], c["world"]) for m in ctx.db.party_members(party_id)
           for c in ch.list_characters(ctx.db, m["discord_id"])}
    return [s for s in ctx.db.party_pf(party_id) if s["char_name"] and _key(s["char_name"], s["char_world"]) not in own]


def expected_found(ctx, party_id, players):
    """How many of the party's expected players are among `players`: a member counts once when any of their linked
    characters is there, a Party Finder seat when its character is. Returns (count, {discord_id: found})."""
    by_member = {m["discord_id"]: any(_has(players, c["name"], c["world"])
                                      for c in ch.list_characters(ctx.db, m["discord_id"]))
                 for m in ctx.db.party_members(party_id)}
    pf = sum(1 for s in _pf_seats(ctx, party_id) if _has(players, s["char_name"], s["char_world"]))
    return sum(by_member.values()) + pf, by_member


async def _try(ctx, char, doc, fight_id, start, end, party_id, read, going):
    """List one character's reports in the window, keep the ones with enough of the party's expected players
    (prog_party_min_members) and score the character on them. Returns (codes of the kept reports the character
    has pulls in, the players of the kept reports), or ([], set()) (FFLogs doesn't know the character, or nothing
    of this party's there). A Party Finder character (id None) is only listed, never refreshed or scored. `going`
    collects the starts of the kept reports' pulls that are still going."""
    own = char["id"] is not None
    if own:
        char, _ = await ch.refresh(ctx.db, ctx.fflogs, char, ctx.now())
    try:
        codes = await progscore.window_codes(ctx, char, start, end)
    except progscore.CharacterNotFound:
        codes = []
    need = ctx.cfg.get("prog_party_min_members", 4)
    kept, players, running = [], set(), {}
    encounters = _encounters(ctx, fight_id, doc)
    for code in codes:
        if code not in read:                           # one read per report per search: candidates share reports
            read[code], running[code] = await report_players(ctx, code, encounters, start, end)
        here = read[code]
        found, _ = expected_found(ctx, party_id, here)
        if found >= need:
            kept.append(code)
            going.update(running.get(code, ()))
            players |= set(here)
        else:
            log.info("party-end search of party %s: report %s (through %s) has %d of the party's expected players; "
                     "not this party's", party_id, code, char["name"], found)
    if not own:
        return kept, players
    pulls = _window_pulls(await _score(ctx, char, doc, fight_id, kept), start, end) if kept else {}
    ctx.db.count_fflogs_find(char["lodestone_id"], bool(pulls), ctx.now())
    return sorted({key.split("#")[0] for key in pulls}), players


def _party_label(ctx, party):
    """'party 12 (ULTRABLEH 2026-12-13T08:00)' for the log."""
    run = ctx.db.run(party["run_id"])
    return f"party {party['id']} ({run['name'] if run else '?'} {party['slot_key']})"


def _point_label(doc, idx):
    pt = next((p for p in doc.get("points") or [] if p["idx"] == idx), None)
    return f"checkpoint {idx}" + (f" ({pt['phase']}: {pt['name']})" if pt else "")


async def _search_party(ctx, job):
    party = ctx.db.party(job["party_id"])
    doc = _doc_of(ctx, job) if party is not None else None
    if doc is None:
        if party is None:
            ctx.db.finish_prog_job(job["id"], "failed", ctx.now(), "party removed")
        return
    start, end = parse_iso(job["window_start_utc"]), parse_iso(job["window_end_utc"])
    fight_id = job["fight_id"]
    brought = _candidates(ctx, party["id"])
    codes, found_by, players, read, going = [], None, set(), {}, set()
    for char in brought:
        codes, players = await _try(ctx, char, doc, fight_id, start, end, party["id"], read, going)
        if codes or going:
            found_by = char
            break
    label = _party_label(ctx, party)
    if not codes and not going:
        alts = _alts(ctx, party["id"])
        if alts and await _alts_allowed(ctx, party["id"]):
            for char in alts:
                codes, players = await _try(ctx, char, doc, fight_id, start, end, party["id"], read, going)
                if codes or going:
                    found_by = char
                    break
        elif alts:
            log.info("party-end search of %s: %d alt(s) skipped, the hourly FFLogs budget is needed for other "
                     "waiting parties", label, len(alts))
    if not codes and not going:
        for pf in _pf_candidates(ctx, party["id"]):    # last: a Party Finder player whose log has the party
            codes, players = await _try(ctx, pf, doc, fight_id, start, end, party["id"], read, going)
            if codes or going:
                found_by = pf
                break
    if going:                                          # a live log, mid-pull: that pull may be their best one
        log.info("party-end search of %s: a pull is still going in the live log; looking again in %d minutes", label,
                 GOING_WAIT.seconds // 60)
        ctx.db.retry_prog_job(job["id"], ctx.now() + GOING_WAIT, "a pull is still going", counted=False)
        return
    if codes:
        ctx.db.add_party_fflogs_reports(party["id"], codes)
        ctx.db.drop_open_fflogs_maybe(party["id"])
        ctx.db.set_pf_in_log(party["id"], {s["id"]: _has(players, s["char_name"], s["char_world"])
                                           for s in _pf_seats(ctx, party["id"])})
    if codes:                                          # the report has everyone in it: no listing needed for them
        log.info("party-end search of %s: found report %s through %s (window %s to %s UTC)", label, ", ".join(codes),
                 found_by["name"], start.strftime("%m-%d %H:%M"), end.strftime("%m-%d %H:%M"))
        for char in _present(ctx, party["id"], players):     # whichever linked character they played
            if char["id"] != found_by["id"]:
                await _score(ctx, char, doc, fight_id, codes)
        for j in ctx.db.queued_prog_jobs_of_party(party["id"]):
            if j["report_code"] is None:
                ctx.db.finish_prog_job(j["id"], "done", ctx.now())
        return
    waits = ctx.cfg.get("prog_party_retry_minutes", [120, 720])          # logs not uploaded (yet), or they are private
    if ctx.db.fflogs_test(party["id"]):                # a /fflogs test: one try, so the tester isn't left waiting
        waits = []
    if job["attempts"] < len(waits):
        log.info("party-end search of %s: nothing in the slot window yet (%d character(s) tried); "
                 "trying again in %d minutes", label, len(brought), waits[job["attempts"]])
        ctx.db.retry_prog_job(job["id"], ctx.now() + timedelta(minutes=waits[job["attempts"]]),
                              "no pulls in the slot yet")
        return
    maybe = _suggest(ctx, party["id"], read)
    if maybe:
        log.info("party-end search of %s: no sure log after %d tries; asking about report %s", label,
                 job["attempts"] + 1, maybe)
    else:
        log.info("party-end search of %s: no logs found after %d tries; giving up", label, job["attempts"] + 1)
    for j in ctx.db.queued_prog_jobs_of_party(party["id"]):
        if j["report_code"] is None:
            ctx.db.finish_prog_job(j["id"], "no_logs", ctx.now())


NOT_PLAYERS = {("multiple players", ""), ("limit break", "")}         # FFLogs lists these as players


def _suggest(ctx, party_id, read):
    """No report had enough of the party in it: keep the one with the most (at least two known players, one of them a
    member whose prog can be read) to ask about. Never one already accepted or turned down. Returns its code or
    None."""
    before = ctx.db.party_fflogs_maybe(party_id)
    skip = ctx.db.party_fflogs_reports(party_id) | ({before["code"]} if before and before["answer"] else set())
    best, best_found = None, MAYBE_MIN - 1
    for code, players in read.items():
        found, by_member = expected_found(ctx, party_id, players)
        if code not in skip and any(by_member.values()) and found > best_found:
            best, best_found = code, found
    if best is None:
        ctx.db.drop_open_fflogs_maybe(party_id)
        return None
    ctx.db.set_party_fflogs_maybe(party_id, best, [[name, key[1]] for key, name in read[best].items()
                                                   if key not in NOT_PLAYERS])
    return best


def maybe_players(row):
    """The players of a party_fflogs_maybe row, shaped like report_players."""
    return {(name.lower(), world): name for name, world in json.loads(row["players"])}


def _present(ctx, party_id, players):
    """Every linked character of the party's members that is among `players`: people don't always play the one they
    picked."""
    return [c for m in ctx.db.party_members(party_id) for c in ch.list_characters(ctx.db, m["discord_id"])
            if _has(players, c["name"], c["world"])]


def mark_present(ctx, party_id, players):
    """The members' linked characters among `players` for a log that a person says is the party's. Its Party Finder
    players are marked as in the log."""
    present = _present(ctx, party_id, players)
    ctx.db.set_pf_in_log(party_id, {s["id"]: True for s in _pf_seats(ctx, party_id)
                                    if _has(players, s["char_name"], s["char_world"])})
    return present


def accept_maybe(ctx, party_id, by):
    """✅ on the log asked about: it is the party's. Queues reading it; False when it was answered already."""
    if not ctx.db.answer_party_fflogs_maybe(party_id, "yes", by, ctx.now()):
        return False
    row = ctx.db.party_fflogs_maybe(party_id)
    queue_report(ctx, party_id, row["code"], mark_present(ctx, party_id, maybe_players(row)))
    return True


def finalize_party(ctx, party_id):
    """Store how far the party got: the highest checkpoint that at least two members reached inside the slot window
    (one member is enough when only one has logs). Waits while the search (or a hand-given log) is still queued.
    A member counts through any of their characters (someone who played an alt). Returns the row, or None while
    waiting."""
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
    if waiting:
        return None
    members = ctx.db.party_member_characters(party_id)
    accepted = ctx.db.party_fflogs_reports(party_id)   # only the party's own reports make its result
    best = []                                          # each member's highest checkpoint inside the window
    in_log = set()                                     # members with pulls inside the window
    for did in members:
        reached = []
        for char in ch.list_characters(ctx.db, did):
            state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"])
            reached += [i for k, p in _window_pulls(state, start, end).items() if k.split("#")[0] in accepted
                        for i in p["reached"]] if state else []
        if reached:
            best.append(max(reached))
            in_log.add(did)
    need = min(2, len(best))
    idx = max((i for i in set(best) if sum(1 for b in best if b >= i) >= need), default=None)
    found = len(best) + sum(1 for s in _pf_seats(ctx, party_id) if s["in_log"])
    confidence = (None if not best else
                  "sure" if found >= ctx.cfg.get("prog_party_sure_members", 6) else "unsure")
    codes = _report_codes(ctx, party_id) if best else []
    ctx.db.set_party_fflogs(party_id, "checked" if best else "no_logs", idx, len(best), len(members), ctx.now(),
                            confidence=confidence, expected_found=found if best else None,
                            report_code=codes[0] if codes else None)
    ctx.db.set_party_fflogs_members(party_id, {did: did in in_log for did in members})
    if best:
        log.info("party-end search of %s: reached %s, %d of %d members with logs in the window",
                 _party_label(ctx, party), _point_label(doc, idx), len(best), len(members))
    else:
        log.info("party-end search of %s: no member has pulls in the window", _party_label(ctx, party))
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
    target = next((t for t in prog_map.load_targets(ctx) if t.fight_id == fight["id"]), None)
    encounters = set(target.ids) if target else {resolve_encounter(doc, None)}     # every part of a split fight
    fights = [f for f in meta.get("fights") or [] if f.get("encounterID") in encounters]
    if not fights:
        return f"That report has no pulls of {fight['name']}.", []
    lo, hi = party_window(ctx, party)
    at = lambda f: (meta.get("startTime") or 0) + (f.get("startTime") or 0)            # noqa: E731
    inside = [f for f in fights if lo.timestamp() * 1000 <= at(f) <= hi.timestamp() * 1000]
    if not inside:
        return (f"Its pulls of {fight['name']} are not during this party (between <t:{int(lo.timestamp())}:f> and "
                f"<t:{int(hi.timestamp())}:t>)."), []
    ids = {i for f in inside for i in f.get("friendlyPlayers") or []}
    players = {(a["name"].lower(), ""): a["name"] for a in meta["masterData"]["actors"]
               if a.get("type") == "Player" and a["id"] in ids}
    return None, mark_present(ctx, party_id, players)


def queue_report(ctx, party_id, code, chars):
    """Read a hand-given report for these members now. Returns how many lookups were queued."""
    party = ctx.db.party(party_id)
    fight_id = ctx.db.run(party["run_id"])["fight_id"]
    window = party_window(ctx, party)
    ctx.db.add_party_fflogs_reports(party_id, [code])              # given by hand: it is the party's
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
    accepted = ctx.db.party_fflogs_reports(party_id)
    counts = {}
    for char in (c for m in ctx.db.party_members(party_id) for c in ch.list_characters(ctx.db, m["discord_id"])):
        state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"])
        for key in (_window_pulls(state, start, end) if state else {}):
            code = key.split("#")[0]
            if code in accepted:
                counts[code] = counts.get(code, 0) + 1
    return sorted(counts, key=lambda c: -counts[c])


def expected_total(ctx, party_id):
    """How many players the party's log should show: its members and the Party Finder seats that name a character."""
    return (len(ctx.db.party_members(party_id))
            + sum(1 for s in ctx.db.party_pf(party_id) if s["char_name"]))


SCENARIOS = {"normal": "Normal run",
             "alt": "I'm playing a different character than the one I picked",
             "no_char": "A member with no linked character",
             "pf": "A PF player typed by hand",
             "no_upload": "Nobody uploads logs",
             "late": "Logs uploaded late"}


def _maybe_lines(ctx, party_id, maybe, what, test):
    """The question about a log with too few known players: who of the party is in it, and who else."""
    players = maybe_players(maybe)
    found, _ = expected_found(ctx, party_id, players)
    need = ctx.cfg.get("prog_party_min_members", 4)
    lines = [("📜 I found a log that might be yours, but I only recognize "
              f"{found} of your party in it, and I need {need} to be sure." if test else
              f"📜 FFLogs for {what}: I found a log that might be this party's, but I only recognize {found} of its "
              f"players in it, and I need {need} to be sure."),
             f"Log: <https://www.fflogs.com/reports/{maybe['code']}>", "",
             "**Your party**" if test else "**The party**"]
    known = set()
    for did, brought in ctx.db.party_member_characters(party_id).items():
        chars = ([brought] if brought else []) + ch.list_characters(ctx.db, did)
        here = next((c for c in chars if _has(players, c["name"], c["world"])), None)
        known |= {c["name"].lower() for c in chars}
        if here:
            lines.append(f"✅ {ch.label(here)}")
        elif chars:
            lines.append(f"➖ {ch.label(chars[0])}: not in it")
        else:
            lines.append(f"❔ <@{did}>: no linked character, so I can't look for them")
    for s in _pf_seats(ctx, party_id):
        known.add(s["char_name"].lower())
        there = _has(players, s["char_name"], s["char_world"])
        lines.append(f"{'✅' if there else '➖'} {s['char_name']} @ {s['char_world']} (PF)" + ("" if there else ": not in it"))
    others = [name for (low, _), name in players.items() if low not in known]
    if others:
        more = f" and {len(others) - 10} more" if len(others) > 10 else ""
        lines.append("\n**Also in the log:** " + ", ".join(others[:10]) + more)
    lines.append("\nIs this your party's log?" if test else "\nIs this the party's log?")
    return lines


def _not_found(ctx, party_id):
    """Who of the party's expected players is not in its log, and why, as one line; None when everyone is."""
    in_log, out = ctx.db.party_fflogs_members(party_id), []
    for m in ctx.db.party_members(party_id):
        if not in_log.get(m["discord_id"]):
            linked = ch.list_characters(ctx.db, m["discord_id"])
            out.append(f"<@{m['discord_id']}> " + ("(none of their linked characters are in the log)" if linked else
                                                   "(no linked character)"))
    out += [f"{s['char_name']} @ {s['char_world']} (PF player)" for s in _pf_seats(ctx, party_id) if not s["in_log"]]
    return "Not found: " + ", ".join(out) if out else None


def notice_text(ctx, party_id):
    """The organizers' message about a party's FFLogs result, with who checked it or added a log by hand."""
    from .services import checkpoint_label, day_label, et_msg, key_clock
    party, row = ctx.db.party(party_id), ctx.db.party_fflogs(party_id)
    run = ctx.db.run(party["run_id"])
    what = (f"**{run['name']}** party {party['party_index'] + 1}, {day_label(party['slot_key'][:10])} "
            f"{key_clock(party['slot_key'])}")
    again = " (searched again after 🏁 Ended now)" if party["finished_utc"] else ""
    test = ctx.db.fflogs_test(party_id)
    if test:
        what = f"the test party of <@{test['tester_id']}>, {et_msg(parse_iso(party['start_utc']))}"
    maybe = ctx.db.party_fflogs_maybe(party_id)
    if row["status"] == "checked":
        reached = checkpoint_label(ctx.db.checkpoints(run["fight_id"]), row["reached_idx"])
        links = " · ".join(f"<https://www.fflogs.com/reports/{c}>" for c in _report_codes(ctx, party_id)[:5])
        expected = expected_total(ctx, party_id)
        given = bool(row["report_code"]) and (                     # a person said it is the party's: don't doubt it
            (maybe and maybe["answer"] == "yes" and maybe["code"] == row["report_code"])
            or f"/reports/{row['report_code']}" in (row["manual_link"] or ""))
        if row["confidence"] == "unsure" and not given:
            head = (f"📜 FFLogs for {what}{again}: reached **{reached}**, but only {row['expected_found']} of "
                    f"{expected} expected players are in the log, so I'm not sure it's this party's. "
                    "Add the right log link if you have one.")
        elif row["expected_found"] is not None:
            head = (f"📜 FFLogs for {what}{again}: reached **{reached}** ({row['expected_found']} of {expected} "
                    "expected players in the log). Is that right?")
        else:                                          # checked before confidence existed
            head = (f"📜 FFLogs for {what}{again}: reached **{reached}** ({row['members_checked']}/"
                    f"{row['members_total']} members with logs). Is that right?")
        missing = _not_found(ctx, party_id) if row["expected_found"] is not None else None
        lines = [head, *([missing] if missing else []), f"Logs: {links or 'none'}"]
    elif maybe and maybe["answer"] is None:
        lines = _maybe_lines(ctx, party_id, maybe, what, test)
    elif maybe and maybe["answer"] == "yes":
        reading = bool(ctx.db.queued_prog_jobs_of_party(party_id))
        lines = [f"📜 FFLogs for {what}: ✅ <@{maybe['answered_by']}> says this is the party's log. "
                 + ("I'm reading it now and will post the result here." if reading else
                    "I couldn't read any pulls of the party's linked characters in it. Add another log link if you "
                    "have one."), f"Log: <https://www.fflogs.com/reports/{maybe['code']}>"]
    elif maybe:
        lines = [f"🔎 FFLogs for {what}: ❌ <@{maybe['answered_by']}> says the log I found isn't this party's. Add the "
                 "right log link if you have one."]
    else:
        lines = [f"🔎 FFLogs found no logs for {what}{again} ({row['members_total']} members; logs may be private, "
                 "not uploaded, or nobody has a linked character). Add a log link if you have one."]
    if test and test["given_code"]:                    # an already played party: did the search find the linked log?
        url = f"<https://www.fflogs.com/reports/{test['given_code']}>"
        if test["given_code"] not in ctx.db.party_fflogs_reports(party_id) | ({maybe["code"]} if maybe else set()):
            lines.append(f"🕘 The search didn't find the log the tester linked: {url}. 📎 **Add log link** reads it.")
        elif not row["manual_link"]:
            lines.append("🕘 This is the log the tester linked.")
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
    from .fflogs_views import party_view
    from .services import find_channel, server_setting
    posted = 0
    for r in ctx.db.party_fflogs_to_post():
        party = ctx.db.party(r["party_id"])
        ctx.db.mark_party_fflogs_posted(r["party_id"], ctx.now())        # once, even when the post fails
        if party is None:
            continue
        guild_id = ctx.db.run(party["run_id"])["guild_id"]
        text, view = notice_text(ctx, r["party_id"]), party_view(ctx, r["party_id"])
        test = ctx.db.fflogs_test(r["party_id"])
        if test:                                      # a /fflogs test: the tester gets it in the parties channel
            from .fflogs_test import results_channel
            mine = await find_channel(ctx, results_channel(ctx, guild_id), warn=False)
            scenario = SCENARIOS.get(test["scenario"] or "")
            body = (f"<@{test['tester_id']}> 🧪 Your FFLogs test is in." + (f" You were testing: {scenario}." if scenario
                                                                             else "") + "\n" + text)
            if mine is not None:
                try:
                    await mine.send(body[:1990], view=view, suppress_embeds=True,
                                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=int(test["tester_id"]))],
                                                                             roles=False, everyone=False))
                    posted += 1
                except Exception:
                    log.warning("could not post the FFLogs test result of party %s", r["party_id"], exc_info=True)
            text = f"🧪 Test by <@{test['tester_id']}>: {text}"[:1990]
        channel = await find_channel(ctx, server_setting(ctx, guild_id, "reminder_channel_id"), warn=False)
        if channel is None:
            continue
        try:
            await channel.send(text, view=view, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            posted += 1
        except Exception:
            log.warning("could not post the FFLogs result of party %s", r["party_id"], exc_info=True)
    return posted
