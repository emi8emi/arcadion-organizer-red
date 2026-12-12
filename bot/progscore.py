"""Prog scoring glue: prog point files and stored scorer state per character.

No Discord imports. The scorer itself (prog_scorer.py, progpoints.py, fflogs_api.py) is a standalone,
stdlib-only package that is copied here unchanged.

Points tagged `cleanup` do not change the reached prog; how often a character got past them is counted in
cleanup_passes.py and used for seating (trust.py).
"""
import json
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone

from . import prog_scorer, progpoints
from .config import ROOT
from .db import iso
from .fflogs_api import FFLogsError


log = logging.getLogger("raidbot")
ProgPointError, ScorerError = progpoints.ProgPointError, prog_scorer.ScorerError


# ------------------------------------------------------------------ prog point files

def points_path(cfg, fight):
    """prog_points/<short name>.json next to config.json (folder = cfg['prog_points_dir'])."""
    folder = ROOT / cfg.get("prog_points_dir", "prog_points")
    return folder / f"{fight['short_name'] or fight['name']}.json"


def load_doc(cfg, fight):
    """The fight's prog point document. Raises ProgPointError with a readable message."""
    path = points_path(cfg, fight)
    if not path.exists():
        raise ProgPointError(f"There is no prog point file for {fight['name']} (expected {path.name}).")
    return with_clear(progpoints.load_points(path))


def with_clear(doc):
    """Every fight ends with a 'Clear' point that only checks for a kill. Added unless the file has one."""
    pts = doc["points"]
    if not pts or any(p["name"].lower() == "clear" for p in pts):
        return doc
    last = pts[-1]
    return progpoints.load_points({**doc, "points": pts + [
        {"idx": last["idx"] + 1, "phase": last["phase"], "name": "Clear", "mode": "all",
         "conditions": [{"type": "kill"}], "tags": []}]})


def _rows(doc):
    return [(p["idx"], p["phase"], p["name"]) for p in sorted(doc["points"], key=lambda p: p["idx"])]


def checkpoints_match(db, fight_id, doc):
    """Do the fight's checkpoints equal the prog point file? Scorer idx values are only meaningful if so."""
    return checkpoints_match_rows(db.checkpoints(fight_id), doc)


def checkpoints_match_rows(checkpoints, doc):
    """checkpoints_match for checkpoint rows already read."""
    return [(c["idx"], c["phase"], c["name"]) for c in checkpoints] == _rows(doc)


def checkpoint_remap(old, new):
    """{old idx: new idx} for moving stored checkpoint numbers from one list of (idx, phase, name) to another.

    A point is matched by (phase, name); failing that by (position of its phase, name) when both lists have the
    same number of phases (a renamed phase); failing that by a name that is unique in both. A point that
    matches nothing becomes the nearest earlier point that did (0 if none): a conservative prog, never a higher one."""
    def phases(rows):
        out = []
        for _, ph, _ in rows:
            if ph.lower() not in out:
                out.append(ph.lower())
        return out
    old_ph, new_ph = phases(old), phases(new)
    same_phases = len(old_ph) == len(new_ph)
    by_phase_name = {(ph.lower(), n.lower()): i for i, ph, n in new}
    by_pos_name = {(new_ph.index(ph.lower()), n.lower()): i for i, ph, n in new}
    names = [n.lower() for _, _, n in new]
    old_names = [n.lower() for _, _, n in old]
    out, last = {}, 0
    for idx, ph, n in sorted(old):
        hit = by_phase_name.get((ph.lower(), n.lower()))
        if hit is None and same_phases:
            hit = by_pos_name.get((old_ph.index(ph.lower()), n.lower()))
        if hit is None and names.count(n.lower()) == 1 and old_names.count(n.lower()) == 1:
            hit = next(i for i, _, nn in new if nn.lower() == n.lower())
        last = out[idx] = last if hit is None else hit
    return out


def _apply_remap(db, fight_id, encounter, remap):
    """Rewrite every stored checkpoint number that belongs to this fight. Returns how many rows changed."""
    changed = 0
    conn = db.conn

    def rewrite(select, update, params=()):
        """`select` returns the row's key columns, then the checkpoint number last; `update` takes (new, *key)."""
        nonlocal changed
        for row in conn.execute(select, params).fetchall():
            *key, old = tuple(row)
            new = remap.get(old, old)
            if new != old:
                conn.execute(update, (new, *key))
                changed += 1
    runs = "(SELECT id FROM runs WHERE fight_id = ?)"
    rewrite(f"SELECT run_id, day, discord_id, prog_index FROM day_snapshots "
            f"WHERE prog_index IS NOT NULL AND run_id IN {runs}",
            "UPDATE day_snapshots SET prog_index = ? WHERE run_id = ? AND day = ? AND discord_id = ?", (fight_id,))
    rewrite(f"SELECT id, target_idx FROM parties WHERE target_idx IS NOT NULL AND run_id IN {runs}",
            "UPDATE parties SET target_idx = ? WHERE id = ?", (fight_id,))
    rewrite(f"SELECT party_id, target_idx FROM party_originals WHERE target_idx IS NOT NULL AND run_id IN {runs}",
            "UPDATE party_originals SET target_idx = ? WHERE party_id = ?", (fight_id,))
    rewrite("SELECT discord_id, fight_id, prog_index FROM player_prog WHERE fight_id = ?",
            "UPDATE player_prog SET prog_index = ? WHERE discord_id = ? AND fight_id = ?", (fight_id,))
    if encounter is not None:
        for col in ("confirmed_idx", "latest_idx"):
            rewrite(f"SELECT character_id, {col} FROM prog_scores WHERE encounter = {int(encounter)} AND {col} IS NOT NULL",
                    f"UPDATE prog_scores SET {col} = ? WHERE character_id = ? AND encounter = {int(encounter)}")
    return changed


def sync_fight(db, doc, fallback_short=None):
    """Create the fight for this prog point document if needed and make its checkpoints equal the document's.

    Stored checkpoint numbers (players, signup snapshots, party targets, scorer results) are moved to the new
    numbering with `checkpoint_remap`. Returns {'fight_id', 'created', 'changed', 'remapped'}."""
    short = doc.get("encounter") or fallback_short
    if not short:
        raise ProgPointError("The prog point file needs an 'encounter' short name (like UWU).")
    row = db.conn.execute("SELECT * FROM fights WHERE lower(short_name) = lower(?)", (short,)).fetchone()
    created = row is None
    with db.conn:
        if created:
            name = doc.get("display_name") or doc.get("encounter_name") or short
            if db.conn.execute("SELECT 1 FROM fights WHERE name = ?", (name,)).fetchone():
                name = f"{name} ({short})"
            fight_id = db.conn.execute("INSERT INTO fights (name, short_name) VALUES (?, ?) RETURNING id",
                                       (name, short)).fetchone()["id"]
        else:
            fight_id = row["id"]
        old = [(c["idx"], c["phase"], c["name"]) for c in db.checkpoints(fight_id)]
        new = _rows(doc)
        changed = old != new
        remapped = 0
        if changed:
            remap = checkpoint_remap(old, new) if old else {}
            db.conn.execute("DELETE FROM checkpoints WHERE fight_id = ?", (fight_id,))
            db.conn.executemany("INSERT INTO checkpoints (fight_id, idx, phase, name) VALUES (?, ?, ?, ?)",
                                [(fight_id, *r) for r in new])
            if remap:
                remapped = _apply_remap(db, fight_id, doc.get("encounter_id"), remap)
    return {"fight_id": fight_id, "created": created, "changed": changed, "remapped": remapped}


def sync_fights(db, folder):
    """Sync every prog point file in `folder` (prog_points/*.json). A broken file is logged and skipped."""
    reports = []
    folder = Path(folder)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            doc = with_clear(progpoints.load_points(path))
            rep = sync_fight(db, doc, path.stem)
        except (ProgPointError, OSError) as e:
            log.warning("prog point file %s skipped: %s", path.name, e)
            continue
        if rep["created"] or rep["changed"]:
            log.info("fight %s synced from %s (%d stored number(s) moved)", rep["fight_id"], path.name, rep["remapped"])
        reports.append(rep)
    return reports


# ------------------------------------------------------------------ stored state

def load_state(db, char_id, encounter):
    row = db.conn.execute("SELECT state FROM prog_scores WHERE character_id = ? AND encounter = ?",
                          (char_id, encounter)).fetchone()
    return json.loads(row["state"]) if row else None


def save_state(db, char_id, encounter, state, now):
    with db.conn:
        db.conn.execute("""INSERT INTO prog_scores (character_id, encounter, state, updated_utc) VALUES (?, ?, ?, ?)
                           ON CONFLICT (character_id, encounter)
                           DO UPDATE SET state = excluded.state, updated_utc = excluded.updated_utc""",
                        (char_id, encounter, json.dumps(state), iso(now)))


# ------------------------------------------------------------------ the two modes

# ------------------------------------------------------------------ confirmed prog (never goes down)

def get_scores(db, char_id, encounter):
    return db.conn.execute("SELECT * FROM prog_scores WHERE character_id = ? AND encounter = ?",
                           (char_id, encounter)).fetchone()


def record_result(db, char_id, encounter, chosen, mode, state, now, replace=False):
    """Store this run's highest as `latest`, and raise `confirmed` if it beats it. Returns (row, raised).
    `replace`: the scores were redone with new prog points over all recent reports, so `confirmed` takes the new
    highest even when it is lower (`raised` still means higher)."""
    row = get_scores(db, char_id, encounter)
    raised = bool(chosen) and (row["confirmed_idx"] is None or chosen["idx"] > row["confirmed_idx"])
    lowered = bool(chosen) and replace and row["confirmed_idx"] is not None and chosen["idx"] < row["confirmed_idx"]
    with db.conn:
        db.conn.execute("UPDATE prog_scores SET latest_idx = ?, latest_mode = ?, latest_utc = ? "
                        "WHERE character_id = ? AND encounter = ?",
                        (chosen["idx"] if chosen else None, mode, iso(now), char_id, encounter))
        if raised or lowered:
            at_ms = (state["pulls"].get(chosen.get("pull")) or {}).get("at")
            when = datetime.fromtimestamp(at_ms / 1000, timezone.utc) if at_ms else now
            db.conn.execute("UPDATE prog_scores SET confirmed_idx = ?, confirmed_mode = ?, confirmed_utc = ? "
                            "WHERE character_id = ? AND encounter = ?",
                            (chosen["idx"], mode, iso(when), char_id, encounter))
    return get_scores(db, char_id, encounter), raised


def store_reached(ctx, char, doc, state, replace=False):
    """Store the highest point `state` shows as this character's reached prog (it only ever goes up,
    unless `replace`: see record_result). Returns (prog_scores row, raised). The prog the player selected when
    signing up is never touched."""
    enc = doc["encounter_id"]
    stored = get_scores(ctx.db, char["id"], enc)
    if stored is None:
        with ctx.db.conn:
            ctx.db.conn.execute("INSERT INTO prog_scores (character_id, encounter, state, updated_utc) VALUES (?, ?, ?, ?) "
                                "ON CONFLICT DO NOTHING", (char["id"], enc, json.dumps(state), iso(ctx.now())))
        stored = get_scores(ctx.db, char["id"], enc)
    return record_result(ctx.db, char["id"], enc, state.get("highest"), "normal", state, ctx.now(), replace=replace)


# ------------------------------------------------------------------ scoring

async def recent_codes(ctx, char, count, hours):
    """Codes of the character's newest reports, at most `count`, and only those that started within `hours`
    (hours 0/None = no time limit)."""
    since = (ctx.now() - timedelta(hours=hours)).timestamp() * 1000 if hours else None
    codes, page = [], 1
    while len(codes) < count:
        limit = min(count - len(codes), 100)
        if char["fflogs_id"]:
            data = await ctx.fflogs.query(prog_scorer.CHAR_ID_QUERY, {"id": int(char["fflogs_id"]), "limit": limit, "page": page})
        else:
            data = await ctx.fflogs.query(prog_scorer.CHAR_QUERY, {
                "name": char["name"], "server": char["world"].lower(),
                "region": ctx.cfg.get("lodestone_region", "na").upper(), "limit": limit, "page": page})
        found = ((data or {}).get("characterData") or {}).get("character")
        if not found:
            raise CharacterNotFound(f"Character {char['name']} not found on FFLogs.")
        reports = found["recentReports"]
        old = False
        for r in reports["data"]:                       # newest first
            if since is not None and r["startTime"] < since:
                old = True
                break
            codes.append(r["code"])
        if old or not reports.get("has_more_pages") or not reports["data"]:
            break
        page += 1
    return codes[:count]


class CharacterNotFound(FFLogsError):
    """FFLogs doesn't know the character (or hides it): asking again won't help, unlike an outage."""


async def _report_page(ctx, char, limit, page):
    if char["fflogs_id"]:
        data = await ctx.fflogs.query(prog_scorer.CHAR_ID_QUERY, {"id": int(char["fflogs_id"]), "limit": limit,
                                                                  "page": page})
    else:
        data = await ctx.fflogs.query(prog_scorer.CHAR_QUERY, {
            "name": char["name"], "server": char["world"].lower(),
            "region": ctx.cfg.get("lodestone_region", "na").upper(), "limit": limit, "page": page})
    found = ((data or {}).get("characterData") or {}).get("character")
    if not found:
        raise CharacterNotFound(f"Character {char['name']} not found on FFLogs.")
    return found["recentReports"]


async def window_codes(ctx, char, start, end, per_page=10, max_pages=3):
    """Codes of the character's reports that overlap [start, end] (newest first). A report that began hours
    earlier (one log for the whole evening) counts while it ran into the window. Raises CharacterNotFound."""
    lo, hi = start.timestamp() * 1000, end.timestamp() * 1000
    oldest = lo - timedelta(hours=24).total_seconds() * 1000          # no log runs longer than a day
    codes = []
    for page in range(1, max_pages + 1):
        reports = await _report_page(ctx, char, per_page, page)
        for r in reports["data"]:                                       # newest first
            if r["startTime"] < oldest:
                return codes
            if r["startTime"] <= hi and (r.get("endTime") or r["startTime"]) >= lo:
                codes.append(r["code"])
        if not reports.get("has_more_pages") or not reports["data"]:
            break
    return codes


async def score_reports(ctx, char, doc, fight_id, codes):
    """Score the character's pulls in these reports into their stored state and return it. A fight FFLogs splits
    into encounters (M12S) is scored part by part against its own points, a later part's pulls counting every
    point of the earlier parts as reached."""
    from . import prog_map
    target = next((t for t in prog_map.load_targets(ctx) if t.fight_id == fight_id), None)
    if target is None or not target.parts:
        state, _ = await score_character(ctx, char, doc, codes=codes)
        return state
    enc = doc["encounter_id"]
    state = load_state(ctx.db, char["id"], enc)
    try:
        if state is not None:
            prog_scorer.check_state(state, doc, char["name"], enc)
    except ScorerError:
        state = None
    state = state or prog_scorer.new_state(doc, char["name"], enc)
    for i, (part_enc, _, part) in enumerate(target.encounters):
        part_doc = prog_map._part_doc(target, part_enc)
        earlier = {p["idx"] for p in doc["points"] if p["phase"] in target.parts[:target.parts.index(part)]}
        scored, _ = await score_character(ctx, char, part_doc, codes=codes, persist=False)
        for key, pull in scored["pulls"].items():
            if pull.get("highest") is not None:
                pull = {**pull, "reached": sorted(set(pull.get("reached") or []) | earlier)}
            state["pulls"][key] = pull
    prog_scorer.refresh_highest(state)
    save_state(ctx.db, char["id"], enc, state, ctx.now())
    return state


def is_unreadable_report(error):
    """A report FFLogs will never show us (archived for subscribers only): skip it, do not retry the job."""
    return "archived" in str(error).lower()


async def score_character(ctx, char, doc, *, count=10, hours=24, reset=False, progress=None, codes=None,
                          persist=True, state=None):
    """Score a character's recent logs, keeping the stored state up to date after every report.

    Only reports from the last `hours` hours are read (0 = no limit; `count` always applies). Returns
    (state, restarted_reason or None). Raises FFLogsError (FFLogs trouble) or ProgPointError.
    persist=False reads and writes nothing in the database (the character need not be registered; pass the `state`
    of an earlier call to continue it)."""
    enc = prog_scorer.resolve_encounter(doc, None)
    state, restarted = state if not persist else (None if reset else load_state(ctx.db, char["id"], enc)), None
    if state is not None and persist:
        try:
            prog_scorer.check_state(state, doc, char["name"], enc)
        except ScorerError as e:                  # prog points edited, or the character was renamed
            state, restarted = None, str(e)
    if state is None:
        state = prog_scorer.new_state(doc, char["name"], enc)
    if codes is None:                              # a caller scoring several fights lists the reports once and passes them
        codes = await recent_codes(ctx, char, count, hours)
    async def run(part):
        return await prog_scorer.score_player_async(
            ctx.fflogs.query, doc, state, char["name"], enc, reports=part, progress=progress,
            server=char["world"].lower(),
            checkpoint=(lambda st: save_state(ctx.db, char["id"], enc, st, ctx.now())) if persist else None)
    if codes:                                     # (an empty list would make the scorer fetch its own)
        try:
            state = await run(codes)
        except FFLogsError as e:
            if not is_unreadable_report(e) or len(codes) == 1:
                if is_unreadable_report(e):
                    codes = []                    # the only report is archived: nothing to read
                else:
                    raise
            for code in codes if len(codes) > 1 else []:      # find the unreadable one(s): go report by report
                try:
                    state = await run([code])
                except FFLogsError as e2:
                    if not is_unreadable_report(e2):
                        raise
    if persist:
        save_state(ctx.db, char["id"], enc, state, ctx.now())
    return state, restarted


# ------------------------------------------------------------------ registration lookups

def reached_idx(db, cfg, fight, char_id):
    """The highest checkpoint FFLogs showed this character reaching in `fight`, or None."""
    if not char_id:
        return None
    try:
        doc = load_doc(cfg, fight)
    except ProgPointError:
        return None
    row = get_scores(db, char_id, doc["encounter_id"])
    return row["confirmed_idx"] if row else None
