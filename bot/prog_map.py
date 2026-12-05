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

from . import progpoints, progscore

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


def rank_key(pull):
    """Further is better: a later phase (intermissions counted), then a lower boss %."""
    pct = pull.get("fightPercentage")
    return (pull.get("lastPhaseAsAbsoluteIndex") or 0, -(100.0 if pct is None else pct))


def clear_idx(target):
    return next(p["idx"] for p in target.doc["points"] if p["name"].lower() == "clear")


def _summary_pull(target, points, pull):
    """The dict progpoints.evaluate reads, built from the report list's fields alone (no event download)."""
    duration = max(0.0, ((pull.get("endTime") or 0) - (pull.get("startTime") or 0)) / 1000)
    built = {"duration": duration, "kill": bool(pull.get("kill")), "casts": [],
             "phases": [{"id": i, "t": float(i)} for i in range(1, (pull.get("lastPhaseAsAbsoluteIndex") or 0) + 2)]}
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
