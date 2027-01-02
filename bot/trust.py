"""Prog trust: where a player is ready to be seated, from their claim, what FFLogs shows, and their track record.

The export gives the solver two numbers per player (inside `scores`, so the fingerprint does not move):
`ready_prog`, where they belong, and `max_prog`, the furthest they may be seated. The selected prog is never changed.
Design: docs/superpowers/specs/2026-12-05-prog-trust-design.md, seating from
docs/superpowers/specs/2026-12-10-trust-seating-v2-design.md.
"""
from dataclasses import dataclass
from datetime import datetime

from . import cleanup_passes

RULES = "trust-3"                 # change it with the rules: records are compared per version (trust_records.py)
BANDS = ("low", "medium", "high")
ROADBLOCK = "cleanup"


@dataclass(frozen=True)
class Evidence:
    shown: int | None                 # furthest checkpoint FFLogs confirms; None = no character, no logs or unchecked
    last_played: datetime | None      # newest sign of playing this fight (pull, kill, ended bot party)
    last_active: datetime | None      # newest report of any content
    kills: int
    passes: dict | None = None        # {cleanup idx: times got past it}; None = not counted (seated as before)


@dataclass(frozen=True)
class Placement:
    ready: int
    max: int
    why: str                          # empty when the claim stands
    unready_scale: float = 1.0        # the solver's charge for a seat above ready is multiplied by this


def _phases(cps):
    order = []
    for c in cps:
        if c["phase"] not in order:
            order.append(c["phase"])
    return order


def _phase_of(cps, idx):
    return next(c["phase"] for c in cps if c["idx"] == idx)


def _next_phase(cps, idx):
    """[idx, ...] of the phase after idx's phase, or [] in the last phase."""
    order = _phases(cps)
    at = order.index(_phase_of(cps, idx))
    return [c["idx"] for c in cps if at + 1 < len(order) and c["phase"] == order[at + 1]]


def _roadblocks(cps, shown, claim):
    return [c for c in cps if ROADBLOCK in (c.get("tags") or []) and shown <= c["idx"] < claim]


def gap_kind(cps, shown, claim):
    """'none' (the claim is backed), 'small' (the next checkpoint, no roadblock), 'stretch' (up to the end of the
    next phase, or any roadblock crossed) or 'far'."""
    if claim <= shown:
        return "none"
    if claim == shown + 1 and not _roadblocks(cps, shown, claim):
        return "small"
    nxt = _next_phase(cps, shown)
    return "far" if nxt and claim > max(nxt) else "stretch"


def band_of(value, cfg):
    if value < cfg.get("trust_band_low", 0.4):
        return "low"
    return "high" if value >= cfg.get("trust_band_high", 0.7) else "medium"


def _days(at, then):
    return None if then is None else (at - then).total_seconds() / 86400


def rust_steps(ev, at, cfg):
    """Checkpoints of rust: time away from the fight, plus one for no logs at all lately, capped by experience."""
    steps = 0
    away = _days(at, ev.last_played)
    if away is not None:
        steps = sum(1 for d in cfg.get("rust_days", [45, 90, 180]) if away >= d)
    idle = _days(at, ev.last_active)
    if idle is not None and idle >= cfg.get("rust_inactive_days", 14):
        steps += 1
    many, cap_many = cfg.get("rust_cap_experienced", [10, 1])
    if ev.kills >= many:
        steps = min(steps, cap_many)
    elif ev.kills >= 1:
        steps = min(steps, cfg.get("rust_cap_some", 2))
    return steps


STEPS = {"low": (0, 1), "medium": (1, 2), "high": (1, 2)}   # (normal, tentative) checkpoints past the logs


def place(cps, claim, ev, band, at, cfg, helper=False, grace=False):
    """Placement for one player on one fight: L = the logs after rust; low sits at L and may try L+1, medium and high
    sit at L+1 and may try L+2 (high cheaper, and cleanup checkpoints do not hold them back; for the others every
    cleanup passed costs a step). Momentum judges a claim above L one band lower. In grace the claim is never capped."""
    s = ev.shown
    if helper or s is None:
        return Placement(claim, claim, "")
    first = min(c["idx"] for c in cps)
    last = max(c["idx"] for c in cps)
    steps = rust_steps(ev, at, cfg)
    rusted = logs = max(first, s - steps)
    eff = band
    away = _days(at, ev.last_played)
    if (away is None or away >= cfg.get("trust_momentum_days", 30)) and band != "low":
        eff = BANDS[BANDS.index(band) - 1]
    counted = ev.passes is not None and eff != "high"

    def holds(c):                                   # a cleanup that still costs a step (and, below the logs, caps)
        return not counted or not cleanup_passes.proven(c["idx"], s, ev.kills, ev.passes.get(c["idx"], 0), cfg)

    capped = None
    if counted:
        capped = next((c for c in sorted(cps, key=lambda c: c["idx"]) if ROADBLOCK in (c.get("tags") or [])
                       and c["idx"] < logs and holds(c)), None)
        if capped is not None:
            logs = capped["idx"]                    # seated as still progging it
    if claim <= logs:
        return Placement(claim, claim, "")
    normal, tentative = STEPS[eff]
    ready = mx = logs
    for seat in range(logs + 1, min(claim, last) + 1):
        k = seat - logs
        if eff != "high":
            k += len([c for c in _roadblocks(cps, logs, seat) if holds(c)])
        if k <= normal:
            ready = mx = seat
        elif k <= tentative:
            mx = seat
    if grace:
        mx = claim
    scale = cfg.get("trust_high_unready_scale", 0.5) if eff == "high" else 1.0
    if (ready, mx) == (claim, claim):
        return Placement(claim, claim, "", scale)
    # only cleanups before the furthest seat the table alone would give can have cost a step
    reach = min(claim, last, logs + tentative)
    blocks = [c for c in _roadblocks(cps, logs, reach) if holds(c) and c is not capped] if eff != "high" else []
    why = ((f"{capped['name']} passed {ev.passes.get(capped['idx'], 0)}/{cfg.get('cleanup_passes_needed', 3)}, "
            if capped is not None else "") + (f"past {blocks[0]['name']}, " if blocks else "")
           + f"{eff} trust" + (" (not played lately)" if eff != band else ""))
    if steps and rusted < s:
        idle = _days(at, ev.last_active)
        why += ("; rust: " + (f"{int(away)} days away" if away is not None and away >= cfg.get("rust_days", [45])[0]
                              else f"no logs for {int(idle)} days"))
    if grace:
        why += "; grace"
    return Placement(ready, mx, why, scale)


# ------------------------------------------------------------------ trust from the track record

@dataclass(frozen=True)
class Trust:
    value: float                      # 0..1
    band: str                         # low / medium / high (the override's, when there is one)
    events: int                       # events on this fight
    override: str | None


HELD_BACK = {"not_ready": 0.0, "early_wipes": 0.0, "needed_helpers": 0.5}


def _encounters(db, cfg, fight_ids):
    from . import progscore
    out = {}
    for fid in fight_ids:
        try:
            out[fid] = progscore.load_doc(cfg, db.fight(fid))["encounter_id"]
        except progscore.ProgPointError:
            out[fid] = None
    return out


def _parse(text):
    from .db import parse_iso
    return parse_iso(text) if text else None


def events_of(db, cfg, ids, at):
    """{(discord_id, fight_id): [event values]}: 1 = a claim held up, 0 = it did not (0.5 = needed helpers).
    At most one per (run, player, kind); only what was known before `at` counts."""
    from datetime import timedelta
    from .db import iso
    data = db.trust_inputs(ids, iso(at))
    window = timedelta(days=cfg.get("trust_confirm_days", 30))
    enc = _encounters(db, cfg, {r["fight_id"] for k in data for r in data[k]})
    chars = db.characters_with_scores({r["character_id"] for r in data["claims"] if r["character_id"]})
    dates = {}
    for fid in enc:
        lids = [c["lodestone_id"] for c in chars.values()]
        dates[fid] = db.fight_dates(lids, fid) if lids else {}
    out = {}

    def add(did, fid, value):
        out.setdefault((did, fid), []).append(value)

    claim_of = {}
    for r in data["claims"]:
        if r["prog_index"] is None:
            continue
        claim_of[r["run_id"], r["discord_id"]] = r
        c = chars.get(r["character_id"])
        if c is None or enc[r["fight_id"]] is None:
            continue
        conf, conf_utc = c["scores"].get(enc[r["fight_id"]], (None, None))
        taken = _parse(r["taken_utc"])
        if conf is not None and conf >= r["prog_index"]:
            # FFLogs shows the claim now. Backed if it did within the window; else nothing: confirmed_utc moves with
            # every new high, so a player who progressed later must not look as if the claim never held.
            # A claim far below what the logs already showed then proves nothing either.
            easy = (_parse(conf_utc) <= taken
                    and conf - r["prog_index"] > cfg.get("trust_easy_claim_below", 2))
            if not easy and _parse(conf_utc) <= taken + window:
                add(r["discord_id"], r["fight_id"], 1)
            continue
        d = dates[r["fight_id"]].get(c["lodestone_id"]) or {}
        played = max((_parse(d.get(k)) for k in ("last_played_utc", "last_kill_utc", "best_at_utc") if d.get(k)),
                     default=None)
        if at - taken >= window and played is not None and played > taken:
            add(r["discord_id"], r["fight_id"], 0)

    seen = set()
    for r in data["parties"]:
        key = (r["run_id"], r["discord_id"])
        if key in seen or r["target_idx"] is None or r["reached_idx"] < r["target_idx"]:
            continue
        cl = claim_of.get(key)
        c = chars.get(cl["character_id"]) if cl and cl["character_id"] else None
        conf, conf_utc = (c["scores"].get(enc.get(r["fight_id"]), (None, None)) if c else (None, None))
        backed = (cl is not None and conf is not None and conf >= cl["prog_index"]
                  and _parse(conf_utc) <= _parse(r["ended_utc"]))
        if not backed:
            seen.add(key)
            add(r["discord_id"], r["fight_id"], 1)

    held = {}
    for r in data["holdbacks"]:
        if r["reason"] in HELD_BACK:
            k = (r["run_id"], r["target_id"], r["fight_id"])
            held[k] = min(held.get(k, 1.0), HELD_BACK[r["reason"]])
    for (_, did, fid), value in held.items():
        add(did, fid, value)
    return out


def combine(events, fight_id, k):
    """T for fight_id from {fight_id: [values]}: the player's record on other fights is the prior, worth k events."""
    others = [(0.5 * k + sum(v)) / (k + len(v)) for f, v in events.items() if f != fight_id and v]
    prior = sum(others) / len(others) if others else 0.5
    mine = events.get(fight_id, [])
    return (prior * k + sum(mine)) / (k + len(mine))


def trust_many(db, cfg, ids, fight_ids, at):
    """{fight_id: {discord_id: Trust}}: the track record is read once for all the fights."""
    ids = [str(i) for i in ids]
    evs = events_of(db, cfg, ids, at)
    overrides = db.trust_overrides(ids)
    k = cfg.get("trust_prior_weight", 3)
    out = {}
    for fight_id in fight_ids:
        out[fight_id] = {}
        for did in ids:
            mine = {fid: v for (d, fid), v in evs.items() if d == did}
            value = combine(mine, fight_id, k)
            ov = overrides.get((did, fight_id))
            out[fight_id][did] = Trust(value, ov or band_of(value, cfg), len(mine.get(fight_id, [])), ov)
    return out


def trust_of(db, cfg, ids, fight_id, at):
    """{discord_id: Trust} on one fight."""
    return trust_many(db, cfg, ids, [fight_id], at)[fight_id]


# ------------------------------------------------------------------ the export's view

def placements(db, cfg, run, claims, chars, helpers, shown, at):
    """{discord_id: Placement} for the exported players of `run`, as of `at` (the day's snapshot time).

    claims: {did: exported prog}; chars: {did: characters row or None} (the character they bring);
    helpers: ids seated as helpers; shown: {did: FFLogs-confirmed checkpoint} (the export's verified_prog); without it,
    the furthest checkpoint their finished bot parties reached, else the claim stands.
    Empty when the fight has no prog point file."""
    from datetime import timezone
    from . import progscore
    from .db import iso
    try:
        doc = progscore.load_doc(cfg, db.fight(run["fight_id"]))
    except progscore.ProgPointError:
        return {}
    cps = doc["points"]
    ids = list(claims)
    trust = trust_of(db, cfg, ids, run["fight_id"], at)
    lids = {did: c["lodestone_id"] for did, c in chars.items() if c and c["lodestone_id"]}
    dates = db.fight_dates(list(lids.values()), run["fight_id"]) if lids else {}
    passes = db.cleanup_passes(list(lids.values()), run["fight_id"], cleanup_passes.counted_with(doc)) if lids else {}
    party_end = db.last_party_end(ids, run["fight_id"], iso(at))
    seen = db.grace_inputs(ids, run["fight_id"], iso(at), cfg.get("demote_reasons", ["not_ready", "early_wipes"]),
                           cfg.get("holdback_min_reporters", 2))
    out = {}
    for did in ids:
        c = chars.get(did)
        d = dates.get(lids.get(did), {}) if c else {}
        # Real pulls only: confirmed_utc can be the scan time (a clear mirrored without a pull), not a sign of playing.
        played = [_parse(x) for x in (d.get("last_played_utc"), d.get("last_kill_utc"), d.get("best_at_utc"),
                                      party_end.get(did)) if x]
        played = [min(p, at) for p in played]           # played after the snapshot counts as playing at it
        newest = d.get("newest_report_start")
        active = datetime.fromtimestamp(newest / 1000, timezone.utc) if newest else None
        g = seen.get(did)
        # Grace: too few finished parties here to judge them (one with a report ends it).
        grace = (g["parties"] if g else 0) < cfg.get("trust_grace_parties", 3) and not (g and g["reported"])
        logs = shown.get(did)
        if logs is None and g:
            logs = g["reached"]                         # nothing on FFLogs: what their bot parties reached
        counts = passes.get(lids.get(did)) if c and shown.get(did) is not None else None   # FFLogs logs only
        ev = Evidence(logs, max(played, default=None), active, d.get("kills") or 0, counts)
        out[did] = place(cps, claims[did], ev, trust[did].band, at, cfg, helper=did in helpers, grace=grace)
    return out
