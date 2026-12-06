"""Prog trust: where a player is ready to be seated, from their claim, what FFLogs shows, and their track record.

The export gives the solver two numbers per player (inside `scores`, so the fingerprint does not move):
`ready_prog`, where they belong, and `max_prog`, the furthest they may be seated. The selected prog is never changed.
Design: docs/superpowers/specs/2026-12-05-prog-trust-design.md.
"""
from dataclasses import dataclass
from datetime import datetime

BANDS = ("low", "medium", "high")
ROADBLOCK = "cleanup"


@dataclass(frozen=True)
class Evidence:
    shown: int | None                 # furthest checkpoint FFLogs confirms; None = no character, no logs or unchecked
    last_played: datetime | None      # newest sign of playing this fight (pull, kill, ended bot party)
    last_active: datetime | None      # newest report of any content
    kills: int


@dataclass(frozen=True)
class Placement:
    ready: int
    max: int
    why: str                          # empty when the claim stands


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
        steps = sum(1 for d in cfg.get("rust_days", [30, 90, 180]) if away >= d)
    idle = _days(at, ev.last_active)
    if idle is not None and idle >= cfg.get("rust_inactive_days", 14):
        steps += 1
    many, cap_many = cfg.get("rust_cap_experienced", [10, 1])
    if ev.kills >= many:
        steps = min(steps, cap_many)
    elif ev.kills >= 1:
        steps = min(steps, cfg.get("rust_cap_some", 2))
    return steps


def place(cps, claim, ev, band, at, cfg, helper=False):
    """Placement for one player on one fight (the spec's table, then momentum and rust)."""
    s = ev.shown
    if helper or s is None:
        return Placement(claim, claim, "")
    first = min(c["idx"] for c in cps)
    kind = gap_kind(cps, s, claim)
    why = []
    eff = band
    away = _days(at, ev.last_played)
    if kind != "none" and (away is None or away >= cfg.get("trust_momentum_days", 30)) and band != "low":
        eff = BANDS[BANDS.index(band) - 1]
    if kind == "none":
        ready = mx = claim
    elif kind == "small":
        ready = mx = claim if eff in ("medium", "high") else s
    elif kind == "stretch":
        ready, mx = (s, claim) if eff == "high" else (s, s)
    else:
        nxt = [i for i in _next_phase(cps, s) if i < claim]
        ready, mx = (min(nxt), max(nxt)) if eff == "high" and nxt else (s, s)
    if (ready, mx) != (claim, claim):
        blocks = _roadblocks(cps, s, claim)
        what = f"{kind} past {blocks[0]['name']}" if blocks else f"{kind} gap"
        why.append(f"{what}, {eff} trust" + (" (not played lately)" if eff != band else ""))
    steps = rust_steps(ev, at, cfg)
    if steps:
        s_rust = max(first, s - steps)
        new_ready = min(ready, s_rust)
        new_max = min(mx, s) if band == "high" else min(mx, s_rust)
        if (new_ready, new_max) != (ready, mx):
            idle = _days(at, ev.last_active)
            why.append(f"rust: {int(away)} days away" if away is not None and away >= cfg.get("rust_days", [30])[0]
                       else f"rust: no logs for {int(idle)} days")
        ready, mx = new_ready, new_max
    ready = min(ready, mx)
    return Placement(ready, mx, "; ".join(why) if (ready, mx) != (claim, claim) else "")
