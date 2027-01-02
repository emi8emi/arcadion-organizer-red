"""Keeps what is needed to check trust against reality later: every pull the FFLogs lookups download anyway, and what
trust said about each member when their party started. Costs no FFLogs points, and nothing reads it yet
(docs/feedback-and-scoring.md, "Recording for later")."""
import logging
from datetime import timedelta

from . import progpoints, progscore, trust
from .db import iso, parse_iso

log = logging.getLogger("raidbot")
LATE = timedelta(hours=24)        # a party that started longer ago is not recorded any more


def pull_row(target, code, report_start, f, actors, scored):
    """One pull of a report's list. `actors`: the character's ids in the report, None when nobody looked."""
    at = report_start + (f.get("startTime") or 0)
    idx = scored.get((code, f["id"]))
    return {"report_code": code, "pull_id": f["id"], "fight_id": target.fight_id, "encounter_id": f.get("encounterID"),
            "started_utc": _iso_ms(at), "duration_s": round(((f.get("endTime") or 0) - (f.get("startTime") or 0)) / 1000),
            "phase_abs": f.get("lastPhaseAsAbsoluteIndex"), "boss_pct": f.get("fightPercentage"),
            "kill": int(bool(f.get("kill"))),
            "present": None if actors is None else int(bool(actors & set(f.get("friendlyPlayers") or []))),
            "checkpoint_idx": idx, "points_hash": None if idx is None else progpoints.fingerprint(target.doc)}


def _iso_ms(ms):
    from .prog_map import iso_ms
    return iso_ms(ms)


def save_scan(ctx, char, targets, matches, pulls, actors, scored):
    """The pulls one prog map scan read: `pulls` {code: (report start, [fights])}, `actors` {code: ids in it}."""
    rows = [pull_row(t, code, start, f, actors.get(code), scored)
            for t in targets for code, (start, fights) in pulls.items() for f in fights if matches(t, f)]
    _save(ctx, char, rows)


def save_scored(ctx, char, doc, fight_id, state):
    """The pulls scored in full after a party: the character was in all of them."""
    mark, rows = progpoints.fingerprint(doc), []
    for key, p in state["pulls"].items():
        code, _, pull_id = key.rpartition("#")
        if "reached" in p and pull_id.isdigit() and code != "fflogs-map":      # fflogs-map: a kill known without its pull
            rows.append({"report_code": code, "pull_id": int(pull_id), "fight_id": fight_id,
                         "started_utc": _iso_ms(p["at"]) if p.get("at") else None, "kill": int(bool(p.get("kill"))),
                         "present": 1, "checkpoint_idx": p.get("highest"), "points_hash": mark})
    _save(ctx, char, rows)


def _save(ctx, char, rows):
    if not rows or not char["lodestone_id"]:
        return
    try:
        ctx.db.save_pulls(char["lodestone_id"], rows, ctx.now())
    except Exception:                                # a lookup must never fail over a record nobody waits for
        log.exception("could not record the FFLogs pulls of %s", char["name"])


def record_started(ctx):
    """Minute loop: every party that started and has no record yet. Returns how many were recorded."""
    done = 0
    for p in ctx.db.parties_without_forecast(ctx.now() - LATE, ctx.now()):
        try:
            _record(ctx, p)
            done += 1
        except Exception:
            log.exception("could not record what trust says about party %s", p["id"])
            ctx.db.save_forecast(p["id"], [{"discord_id": m["discord_id"], "role": m["role"], "rules": "failed"}
                                           for m in ctx.db.party_members(p["id"])], ctx.now())     # not every minute
    return done


def _record(ctx, party):
    from .votes import demoted_players
    db, cfg = ctx.db, ctx.cfg
    run, day = db.run(party["run_id"]), party["slot_key"][:10]
    fight, at = db.fight(run["fight_id"]), min(ctx.now(), parse_iso(party["started_utc"] or party["start_utc"]))
    members = {m["discord_id"]: m for m in db.party_members(party["id"])}
    snap, demoted = db.snapshot_rows(run["id"], day), demoted_players(db, cfg, at, run["fight_id"])
    live = db.progs_of(list(members), run["fight_id"])
    chars = {did: db.chosen_character(run["id"], day, did) for did in members}
    prog = {did: snap[did]["prog_index"] if did in snap else live.get(did) for did in members}
    logs = {did: progscore.reached_idx(db, cfg, fight, c["id"]) for did, c in chars.items() if c}
    helpers = {did for did, m in members.items() if m["is_helper"]}
    # the same small step down the export makes for players who were reported
    claims = {did: p - (1 if did in demoted and did not in helpers and p > 0 else 0)
              for did, p in prog.items() if p is not None}
    placed = trust.placements(db, cfg, run, claims, chars, helpers, logs, at)
    level = trust.trust_of(db, cfg, list(members), run["fight_id"], at)
    dates = db.fight_dates([c["lodestone_id"] for c in chars.values() if c and c["lodestone_id"]], run["fight_id"])
    rows = []
    for did, m in members.items():
        pl, t, d = placed.get(did), level[did], dates.get(chars[did]["lodestone_id"], {}) if chars[did] else {}
        rows.append({"discord_id": did, "role": m["role"], "is_helper": m["is_helper"], "target_idx": party["target_idx"],
                     "prog_idx": prog[did], "logs_idx": logs.get(did), "ready_idx": pl and pl.ready, "max_idx": pl and pl.max,
                     "trust": t.value, "trust_level": t.band, "trust_events": t.events, "kills": d.get("kills"),
                     "last_played_utc": d.get("last_played_utc"), "rules": trust.RULES})
    db.save_forecast(party["id"], rows, ctx.now())
