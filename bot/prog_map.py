"""The FFLogs prog map: how far a character got on every fight that has a prog point file.

Kills come from FFLogs' rankings (lifetime, every expansion's version of a fight, ~1 point per encounter). Only
fights the character has not cleared need reports: the cheap report list (newest 500), the pulls of reports in
those fights' zones, and the best pull, evaluated against the fight's prog point file. See
docs/superpowers/specs/2026-12-05-fflogs-prog-map-design.md for the measured costs.

A prog point file joins the map through its `fflogs` block (ignored by the vendored loader, read raw here):
    "fflogs": {"encounters": [{"id": 1074, "zone": 59}, ...], "difficulty": 0}
A fight FFLogs splits into several encounters lists them in fight order, each with `"part": "<point phase>"`.
"""
import json
import logging
from dataclasses import dataclass

from . import cleanup_passes, progpoints, progscore

log = logging.getLogger("raidbot")


@dataclass
class Target:
    fight_id: int
    short: str
    doc: dict
    encounters: list           # [(encounter id, zone id, part or None)]
    difficulty: int

    @property
    def zones(self):
        return {z for _, z, _ in self.encounters}

    @property
    def ids(self):
        return {e for e, _, _ in self.encounters}

    @property
    def parts(self):
        return [p for _, _, p in self.encounters if p]

    @property
    def final_encounters(self):
        """The encounters whose kill clears the fight: the last part of a split fight, else every version."""
        return {self.encounters[-1][0]} if self.parts else self.ids

    @property
    def cast_based(self):
        return any(c["type"] == "cast" for p in self.doc["points"] for c in p["conditions"])

    def part_of(self, encounter):
        return next((p for e, _, p in self.encounters if e == encounter), None)

    def part_index(self, encounter):
        """Position of the encounter's part in a split fight (0 for a fight in one piece)."""
        part = self.part_of(encounter)
        return self.parts.index(part) if part in self.parts else 0


def load_targets(ctx):
    """[Target] for every fight whose prog point file loads, matches its checkpoints and has an `fflogs` block."""
    out = []
    for fight in ctx.db.fights():
        try:
            doc = progscore.load_doc(ctx.cfg, fight)
            raw = json.loads(progscore.points_path(ctx.cfg, fight).read_text()).get("fflogs")
        except (progscore.ProgPointError, OSError, ValueError):
            continue
        if not raw or not progscore.checkpoints_match(ctx.db, fight["id"], doc):
            continue
        encounters = [(int(e["id"]), int(e["zone"]), e.get("part")) for e in raw.get("encounters") or []]
        if encounters:
            out.append(Target(fight["id"], fight["short_name"] or fight["name"], doc, encounters,
                              int(raw.get("difficulty") or 0)))
    return out


def rank_key(pull, target=None):
    """Further is better: a later part of a split fight, a later phase (intermissions counted), a lower boss %."""
    pct = pull.get("fightPercentage")
    part = target.part_index(pull.get("encounterID")) if target else 0
    return (part, pull.get("lastPhaseAsAbsoluteIndex") or 0, -(100.0 if pct is None else pct))


def stored_rank(target):
    """rank_key for a stored character_progress row (its best_* fields), for DB.upsert_progress."""
    return lambda r: rank_key({"encounterID": r.get("best_encounter"), "lastPhaseAsAbsoluteIndex": r.get("best_phase_abs"),
                               "fightPercentage": r.get("best_boss_pct")}, target)


def clear_idx(target):
    return next(p["idx"] for p in target.doc["points"] if p["name"].lower() == "clear")


def _summary_pull(target, points, pull):
    """The dict progpoints.evaluate reads, built from the report list's fields alone (no event download)."""
    duration = max(0.0, ((pull.get("endTime") or 0) - (pull.get("startTime") or 0)) / 1000)
    # the list says which phase the pull got to, not when: each later phase is taken to start as late as it can (the
    # pull's end, in order), so "phase reached" holds and "N s into the phase" is never claimed from a summary
    last = (pull.get("lastPhaseAsAbsoluteIndex") or 0) + 1
    built = {"duration": duration, "kill": bool(pull.get("kill")), "casts": [],
             "phases": [{"id": i, "t": 0.0 if i == 1 else max(0.0, duration - (last - i) * 1e-3)}
                        for i in range(1, last + 1)]}
    if not any(c["type"] == "phase" for p in points for c in p["conditions"]):     # single phase: boss % is the HP
        pct = 0.0 if pull.get("kill") else (pull.get("fightPercentage") if pull.get("fightPercentage") is not None else 100.0)
        built["hp"] = [{"name": "boss", "max": 1, "points": [[0.0, 100.0], [duration, pct]]}]
    return built


def summary_checkpoint(target, pull):
    """Highest checkpoint the pull provably reached from its summary, or None. A split fight's pull is evaluated
    against its own part, and every point of an earlier part counts as reached."""
    points = target.doc["points"]
    part = target.part_of(pull.get("encounterID")) if target.parts else None
    floor = None
    if part is not None:
        earlier = target.parts[:target.parts.index(part)]
        floor = max((p["idx"] for p in points if p["phase"] in earlier), default=None)
        points = [p for p in points if p["phase"] == part]
    hit = progpoints.evaluate({**target.doc, "points": points}, _summary_pull(target, points, pull))["highest"]
    reached = [i for i in (floor, hit["idx"] if hit else None) if i is not None]
    return max(reached) if reached else None


# ---------------------------------------------------------------- talking to FFLogs

import asyncio
import copy
from collections import defaultdict
from dataclasses import field
from datetime import datetime, timezone

from . import prog_lookup, prog_scorer, trust_records
from .fflogs_api import FFLogsError
from .db import iso

MAX_PAGES = 5                    # FFLogs: recentReports page must be 1..5, limit 1..100
READ_BATCH = 10                  # reports per query when reading their pulls (complexity limit 50,000)
FIGHT_FIELDS = ("id inProgress encounterID difficulty kill startTime endTime lastPhase lastPhaseAsAbsoluteIndex "
                "lastPhaseIsIntermission fightPercentage friendlyPlayers")


def kind_of(graphql):
    for needle, kind in (("encounterRankings", "kills"), ("recentReports", "report list"),
                         ("masterData", "players"), ("events(", "pull events"), ("fights(", "report pulls")):
        if needle in graphql:
            return kind
    return "other"


class CostMeter:
    """Wraps an FFLogs client and adds up what every request cost, from FFLogs' own `currentRequest` figure
    (exact, unlike the hourly counter, which resets and includes other users of the same client)."""

    def __init__(self, client):
        self.client = client
        self.total = 0.0
        self.by_kind = defaultdict(float)

    async def query(self, graphql, variables):
        body = graphql.rstrip()
        data = await self.client.query(body[:-1] + " rateLimitData { currentRequest } }", variables)
        data = dict(data or {})
        cost = float((((data.pop("rateLimitData", None) or {}).get("currentRequest") or {}).get("total")) or 0)
        self.total += cost
        self.by_kind[kind_of(graphql)] += cost
        return data

    async def rate_limit(self):
        return await self.client.rate_limit()


@dataclass
class ScanResult:
    points: float = 0.0
    by_kind: dict = field(default_factory=dict)
    reports_listed: int = 0
    reports_read: int = 0
    per_fight: dict = field(default_factory=dict)      # fight_id -> stored row (or the row that would be stored)


def _who(ctx, char):
    if char.get("fflogs_id"):
        return "character(id: $id)", "$id: Int!", {"id": int(char["fflogs_id"])}
    return ("character(name: $name, serverSlug: $server, serverRegion: $region)",
            "$name: String!, $server: String!, $region: String!",
            {"name": char["name"], "server": char["world"].lower().replace(" ", "-"),
             "region": ctx.cfg.get("lodestone_region", "na").upper()})


async def _kills(meter, ctx, char, targets):
    who, params, variables = _who(ctx, char)
    parts = []
    for t in targets:
        diff = f", difficulty: {t.difficulty}" if t.difficulty else ""
        parts += [f"e{e}: encounterRankings(encounterID: {e}{diff})" for e in sorted(t.ids)]
    data = await meter.query(f"query ({params}) {{ characterData {{ {who} {{ id hidden {' '.join(parts)} }} }} }}",
                             variables)
    return ((data or {}).get("characterData") or {}).get("character")


def iso_ms(ms):
    """FFLogs epoch milliseconds -> the database's ISO text."""
    return iso(datetime.fromtimestamp(ms / 1000, timezone.utc))


REREAD_MS = 24 * 3600 * 1000      # an incremental read lists again the reports of the day before the newest seen


async def _list(meter, fflogs_id, stop_at, pages=MAX_PAGES):
    """[(code, startTime, zone id or None)] newest first, at most 500. With `stop_at` (the newest report start seen),
    stops at reports more than REREAD_MS older than it: the newest seen may have been a live log still uploading, so
    it and its day are read again (a read only adds to what is stored)."""
    if stop_at is not None:
        stop_at -= REREAD_MS
    out = []
    for page in range(1, pages + 1):
        data = await meter.query("query ($id: Int!, $page: Int!) { characterData { character(id: $id) { "
                                 "recentReports(limit: 100, page: $page) { has_more_pages data { code startTime "
                                 "zone { id } } } } } }", {"id": fflogs_id, "page": page})
        rr = ((data.get("characterData") or {}).get("character") or {}).get("recentReports") or {}
        for r in rr.get("data") or []:
            if stop_at is not None and r["startTime"] <= stop_at:
                return out
            out.append((r["code"], r["startTime"], (r.get("zone") or {}).get("id")))
        if not rr.get("has_more_pages"):
            break
    return out


async def _read_chunk(meter, chunk):
    aliases = " ".join(f'r{j}: report(code: "{code}") {{ fights(killType: Encounters) {{ {FIGHT_FIELDS} }} }}'
                       for j, (code, _, _) in enumerate(chunk))
    data = (await meter.query(f"{{ reportData {{ {aliases} }} }}", {})).get("reportData") or {}
    return {code: (start, [f for f in data[f"r{j}"].get("fights") or [] if not prog_scorer.still_going(start, f)])
            for j, (code, start, _) in enumerate(chunk) if data.get(f"r{j}") is not None}


async def _read_pulls(meter, reports):
    """{code: (report start, [fights])}; reports FFLogs will not show (null, or archived) are left out.
    FFLogs rejects a whole request for one archived report, so such a batch is read again one report at a time."""
    out = {}
    for i in range(0, len(reports), READ_BATCH):
        chunk = reports[i:i + READ_BATCH]
        try:
            out.update(await _read_chunk(meter, chunk))
        except FFLogsError as e:
            if not progscore.is_unreadable_report(e):
                raise
            for one in chunk:
                try:
                    out.update(await _read_chunk(meter, [one]))
                except FFLogsError as e1:
                    if not progscore.is_unreadable_report(e1):
                        raise
    return out


def _norm(text):
    return "".join((text or "").lower().split())


async def _actor_ids(meter, code, char, cache):
    if code not in cache:
        try:
            data = await meter.query(f'{{ reportData {{ report(code: "{code}") {{ masterData {{ '
                                     f'actors(type: "Player") {{ id name server }} }} }} }} }}', {})
        except FFLogsError as e:
            if not progscore.is_unreadable_report(e):
                raise
            data = {}                                   # archived: the character cannot be found in it
        actors = (((data.get("reportData") or {}).get("report") or {}).get("masterData") or {}).get("actors") or []
        cache[code] = {a["id"] for a in actors
                       if _norm(a.get("name")) == _norm(char["name"]) and _norm(a.get("server")) == _norm(char["world"])}
    return cache[code]


def _matches(target, f):
    return f.get("encounterID") in target.ids and (not target.difficulty or f.get("difficulty") == target.difficulty)


async def _best_pull(meter, ctx, char, target, pulls, cache):
    """The furthest (code, start, fight) the character was in; None if none. Pulls are tried best first; each
    report's player list is read once (1 point), and at most prog_best_pull_candidates reports are looked up per
    fight, so a report shared by many groups (whose best pulls are other parties') costs one lookup, not five."""
    n = ctx.cfg.get("prog_best_pull_candidates", 25)
    looked = set()
    for code, start, f in sorted(pulls, key=lambda p: rank_key(p[2], target), reverse=True):
        if code not in looked and code not in cache and len(looked) >= n:
            continue
        looked.add(code)
        if await _actor_ids(meter, code, char, cache) & set(f.get("friendlyPlayers") or []):
            return code, start, f
    return None


def _point(doc, idx):
    pt = next(p for p in doc["points"] if p["idx"] == idx)
    return {"idx": idx, "phase": pt["phase"], "name": pt["name"], "t": 0.0}


def _part_doc(target, encounter):
    """The prog point file a pull is scored against: for a split fight, only its own part's points."""
    part = target.part_of(encounter) if target.parts else None
    if part is None:
        return target.doc
    return {**target.doc, "encounter_id": encounter, "points": [p for p in target.doc["points"] if p["phase"] == part]}


async def _full_checkpoint(meter, ctx, char, target, code, f):
    """Score one pull with the full scorer (boss casts, HP, phases), as the version of the fight it was pulled
    in. Metered. Returns the highest checkpoint idx or None."""
    enc = f["encounterID"]
    doc = _part_doc(target, enc)
    state = prog_scorer.new_state(doc, char["name"], enc)
    bridge = prog_scorer.AsyncBridge(meter.query, asyncio.get_running_loop())
    await asyncio.to_thread(prog_lookup.score_selected, bridge, doc, state, char["name"], enc, {code: {f["id"]}},
                            char["world"].lower())
    his = [p["highest"] for p in state["pulls"].values() if p.get("highest") is not None]
    return max(his) if his else None


def _mirror(ctx, char, target, idx, code, f, start, replace=False):
    """Keep prog_scores (verified_prog, /feedback prog, demotion) in step with the map. `replace`: the map row was
    just rescored with new prog points (a full read), so prog_scores takes `idx` even when it is lower."""
    doc = target.doc
    state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"])
    try:
        if state is not None:
            prog_scorer.check_state(state, doc, char["name"], doc["encounter_id"])
    except progscore.ScorerError:
        state = None
    state = state or prog_scorer.new_state(doc, char["name"], doc["encounter_id"])
    hi = _point(doc, idx)
    prog_scorer.record_pull(state, code or "fflogs-map", f or {"id": 0, "kill": idx == clear_idx(target)},
                            {"highest": hi, "reached": [{"idx": i} for i in range(idx + 1)]},
                            ((start or 0) + ((f or {}).get("startTime") or 0)))
    progscore.save_state(ctx.db, char["id"], doc["encounter_id"], copy.deepcopy(state), ctx.now())
    progscore.store_reached(ctx, char, doc, state, replace=replace)


async def _count_passes(meter, ctx, char, target, cands, row, incremental, cache, scored):
    """{cleanup idx: [(code, fight id, start ms)]}: new passes of the cleanup points only passes can prove (cleanup_passes).
    `scored`: pulls this scan already scored in full ({(code, fight id): idx})."""
    stored = ctx.db.progress_of(char["lodestone_id"]).get(target.fight_id)
    if stored and not incremental and stored["points_hash"] != progpoints.fingerprint(target.doc):
        stored = None                                   # scored with other points: this read's logs replace it
    logs = max((i for i in (row.get("checkpoint_idx"), stored["checkpoint_idx"] if stored else None) if i is not None),
               default=None)
    todo = cleanup_passes.to_count(target.doc, logs, row.get("kills") or 0, ctx.cfg)
    if not todo:
        return {}
    have_hash, have = ctx.db.pass_pulls(char["lodestone_id"], target.fight_id)
    have_ms = ctx.db.pass_times(char["lodestone_id"], target.fight_id)
    counts = ctx.db.pass_counts([char["lodestone_id"]], target.fight_id).get(char["lodestone_id"], {})
    if not incremental and have_hash != cleanup_passes.counted_with(target.doc):
        have, have_ms, counts = {}, {}, {}              # counted with other prog points: this full read starts over
    needed = ctx.cfg.get("cleanup_passes_needed", 3)
    need = {c: needed - counts.get(c, 0) for c in todo if needed - counts.get(c, 0) > 0}
    if not need:
        return {}
    found = await cleanup_passes.count(meter, ctx, char, target, cands, need, have, cache, scored, have_ms)
    at = {(code, f["id"]): start + (f.get("startTime") or 0) for code, start, f in cands}
    return {c: [(*k, at[k]) for k in got] for c, got in found.items()}


async def scan_character(ctx, char, *, persist=True, incremental=False):
    """Map one character: kills first, then only the reports of the fights they have not cleared.
    Raises FFLogsError when FFLogs fails (the job is retried); for a character FFLogs does not know or hides
    only the scan time is stored, so it is asked again at the next recheck. With persist=False nothing is written (for /debug apicost)."""
    char = char if isinstance(char, dict) else {k: char[k] for k in char.keys()}
    meter = CostMeter(ctx.fflogs)
    result = ScanResult()
    targets = load_targets(ctx)
    found = await _kills(meter, ctx, char, targets) if targets else None
    if not found or found.get("hidden"):
        result.points, result.by_kind = meter.total, dict(meter.by_kind)
        if persist and targets and char.get("lodestone_id"):         # stored, so a recheck waits fflogs_stale_days
            ctx.db.save_scan(char["lodestone_id"], None, None, ctx.now())
        return result
    fflogs_id = found["id"]
    rows, best, passes, counted = {}, {}, {}, set()
    for t in targets:
        kills = sum((found.get(f"e{e}") or {}).get("totalKills") or 0 for e in t.final_encounters)
        row = {"kills": kills, "cleared": int(kills > 0)}
        kill_ms = [r.get("startTime") or ((r.get("report") or {}).get("startTime")) for e in t.final_encounters
                   for r in (found.get(f"e{e}") or {}).get("ranks") or []]
        if any(kill_ms):
            row["last_kill_utc"] = iso_ms(max(m for m in kill_ms if m))
        if kills:
            row["checkpoint_idx"] = clear_idx(t)
        else:                                         # kills of an earlier part (M12S door) still count
            for e, _, part in t.encounters:
                if part and e not in t.final_encounters and (found.get(f"e{e}") or {}).get("totalKills"):
                    idx = summary_checkpoint(t, {"encounterID": e, "kill": True, "fightPercentage": 0.0})
                    row["checkpoint_idx"] = max(row.get("checkpoint_idx") or 0, idx or 0)
        rows[t.fight_id] = row
    uncleared = [t for t in targets if not rows[t.fight_id]["cleared"]]
    read_codes = set()                                  # reports whose pulls this scan read (a full read may lower)
    newest = None
    cache = {}                                          # report code -> the character's actor ids in it
    pulls, all_scored = {}, {}                          # what was read, and the pulls scored in full: kept for later
    if not uncleared and char.get("lodestone_id"):      # nothing to read, but when did they last play anything?
        seen = ctx.db.character_scan(char["lodestone_id"]) if incremental else None
        listed = await _list(meter, fflogs_id, seen["newest_report_start"] if seen else None, pages=1)
        result.reports_listed = len(listed)
        newest = listed[0][1] if listed else None
    if uncleared:
        seen = ctx.db.character_scan(char["lodestone_id"]) if incremental and char.get("lodestone_id") else None
        listed = await _list(meter, fflogs_id, seen["newest_report_start"] if seen else None)
        result.reports_listed = len(listed)
        newest = listed[0][1] if listed else None
        zones = set().union(*(t.zones for t in uncleared))
        wanted = [r for r in listed if r[2] is None or r[2] in zones]
        pulls = await _read_pulls(meter, wanted)
        read_codes = set(pulls)
        result.reports_read = len(wanted)
        for t in uncleared:
            cands = [(code, start, f) for code, (start, fs) in pulls.items() for f in fs if _matches(t, f)]
            if cands:
                rows[t.fight_id]["last_played_utc"] = iso_ms(max(start + (f.get("startTime") or 0)
                                                                 for _, start, f in cands))
            hit = await _best_pull(meter, ctx, char, t, cands, cache)
            if hit is None:
                continue
            code, start, f = hit
            row = rows[t.fight_id]
            scored = {}
            row.update({"best_report": code, "best_fight_id": f["id"], "best_encounter": f["encounterID"],
                        "best_phase": f.get("lastPhase"), "best_phase_abs": f.get("lastPhaseAsAbsoluteIndex") or 0,
                        "best_intermission": int(bool(f.get("lastPhaseIsIntermission"))),
                        "best_boss_pct": f.get("fightPercentage"),
                        "best_at_utc": iso(datetime.fromtimestamp((start + (f.get("startTime") or 0)) / 1000,
                                                                  timezone.utc))})
            if f.get("kill") and f["encounterID"] in t.final_encounters:
                row.update({"cleared": 1, "checkpoint_idx": clear_idx(t)})
            else:
                idx = summary_checkpoint(t, f)                     # the full scorer can only add to it
                full_idx = await _full_checkpoint(meter, ctx, char, t, code, f)
                scored[(code, f["id"])] = full_idx
                idx = max(i for i in (idx, full_idx, -1) if i is not None)
                if idx is not None and idx >= 0:
                    row["checkpoint_idx"] = max(row.get("checkpoint_idx") or 0, idx)
            all_scored.update({k: i for k, i in scored.items() if i is not None})
            best[t.fight_id] = (code, f, start)
            if char.get("lodestone_id"):
                passes[t.fight_id] = await _count_passes(meter, ctx, char, t, cands, row, incremental, cache,
                                                         scored)
                counted.add(t.fight_id)
    result.per_fight = rows
    if persist and not incremental and read_codes:
        # a full read lowers a reach only if it found the character in the report the stored best came from: after a
        # rename or world transfer the old reports list them under another name, which proves nothing
        stored = ctx.db.progress_of(char["lodestone_id"])
        for t in targets:
            code = stored[t.fight_id]["best_report"] if t.fight_id in stored else None
            if code in read_codes and not await _actor_ids(meter, code, char, cache):
                read_codes.discard(code)
    result.points, result.by_kind = meter.total, dict(meter.by_kind)
    if persist:
        now = ctx.now()
        for t in targets:
            row = rows[t.fight_id]
            replaced = ctx.db.upsert_progress(char["lodestone_id"], t.fight_id, row, now, rank=stored_rank(t),
                                              points_hash=progpoints.fingerprint(t.doc), full=not incremental,
                                              seen_reports=read_codes)
            if replaced:
                log.info("prog map: %s %s rescored with new prog points: checkpoint %s", char["name"], t.short,
                         row["checkpoint_idx"])
            if row.get("checkpoint_idx") is not None and char.get("id"):
                code, f, start = best.get(t.fight_id, (None, None, None))
                _mirror(ctx, char, t, row["checkpoint_idx"], code, f, start, replace=replaced)
            # only a fight that was cleared or really counted is marked counted; otherwise its counts stay unknown
            done = row.get("cleared") or t.fight_id in counted
            ctx.db.save_cleanup_passes(char["lodestone_id"], t.fight_id, passes.get(t.fight_id, {}),
                                       cleanup_passes.counted_with(t.doc), full=bool(done) and not incremental)
        ctx.db.save_scan(char["lodestone_id"], fflogs_id, newest, now)
        trust_records.save_scan(ctx, char, targets, _matches, pulls, cache, all_scored)
    return result


def restore_mirror(ctx, char):
    """A character linked again from the cache: rebuild its prog_scores (keyed by the new characters.id) from the
    cached map, without asking FFLogs."""
    char = char if isinstance(char, dict) else {k: char[k] for k in char.keys()}
    cached = ctx.db.progress_of(char["lodestone_id"])
    for t in load_targets(ctx):
        row = cached.get(t.fight_id)
        if row is not None and row["checkpoint_idx"] is not None:
            _mirror(ctx, char, t, row["checkpoint_idx"], None, None, None)
