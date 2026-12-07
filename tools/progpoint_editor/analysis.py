"""What the editor shows about many pulls at once. Pure functions over cached pull dicts (see logs.download_pull);
scoring goes through bot/progpoints.py, so the editor and the bot always agree.

A pull without some data (no phases, no HP, no auras) gives "nothing found" for it, never an error."""
import statistics
from collections import defaultdict

from bot import progpoints as pp

_norm = pp._norm


def part_doc(doc, raw, encounter):
    """The points a pull is scored against: for a fight FFLogs splits into parts, only its own part's points
    (the rule prog_map._part_doc uses)."""
    encs = (raw.get("fflogs") or {}).get("encounters") or []
    if not any(e.get("part") for e in encs):
        return doc
    part = next((e.get("part") for e in encs if e.get("id") == encounter), None)
    if part is None:
        return doc
    return {**doc, "points": [p for p in doc["points"] if p["phase"] == part]}


def score(doc, raw, pulls):
    """{pull key: {point idx: time it fired}}."""
    out = {}
    for p in pulls:
        d = part_doc(doc, raw, p.get("encounterID"))
        out[p["key"]] = {pt["idx"]: t for pt in d["points"] if (t := pp.point_time(pt, p)) is not None}
    return out


def order(pulls):
    """Clears first, then wipes by how far they got."""
    return sorted(pulls, key=lambda p: (not p.get("kill"), -(p.get("lastPhase") or 0),
                                        p.get("fightPercentage") if p.get("fightPercentage") is not None else 100))


def groups(pulls, scores, by=None):
    """Pull keys split in two: clears / wipes, or (by = point idx) whether that point fired."""
    if by is None:
        names, test = ("clears", "wipes"), lambda p: bool(p.get("kill"))
    else:
        names, test = (f"reached #{by}", f"not #{by}"), lambda p: by in scores.get(p["key"], {})
    out = {names[0]: [], names[1]: []}
    for p in pulls:
        out[names[0] if test(p) else names[1]].append(p["key"])
    return out


def point_summary(doc, pulls, scores, grps):
    """Per point: [fired, pulls] per group, first/last time it fired, and in how many pulls it fired before the
    point above it."""
    out, prev = [], None
    for pt in doc["points"]:
        i = pt["idx"]
        times = [scores[p["key"]][i] for p in pulls if i in scores.get(p["key"], {})]
        early = 0
        if prev is not None:
            early = sum(1 for p in pulls if i in scores.get(p["key"], {}) and prev in scores[p["key"]]
                        and scores[p["key"]][i] < scores[p["key"]][prev])
        out.append({"idx": i, "hits": {g: [sum(1 for k in keys if i in scores.get(k, {})), len(keys)]
                                       for g, keys in grps.items()},
                    "min": min(times) if times else None, "max": max(times) if times else None, "early": early})
        prev = i
    return out


def hp_at(pull, enemy, t):
    """HP% of `enemy` (None = the enemy with the most HP) at time t: the last sample at or before t."""
    series = pull.get("hp") or []
    if enemy:
        s = next((x for x in series if _norm(x["name"]) == _norm(enemy)), None)
    else:
        s = max(series, key=lambda x: x.get("max", 0), default=None)
    if not s:
        return None
    v = None
    for ts, pct in s["points"]:
        if ts > t:
            break
        v = pct
    return v


def _phase_of(pull, t):
    """(phase id, phase start) of the phase running at t, or (None, 0)."""
    cur = (None, 0.0)
    for ph in pull.get("phases") or []:
        if ph["t"] <= t:
            cur = (ph["id"], ph["t"])
    return cur


def _table(pulls, grps, events, who, kind, name, typ, text):
    text = _norm(text)
    rows = {}
    for p in pulls:
        counted = defaultdict(int)              # (row key, phase) -> occurrences so far
        seen = defaultdict(int)                 # row key -> occurrences in this pull
        for e in sorted(p.get(events) or [], key=lambda e: e["t"]):
            if text and text not in _norm(e.get(name)) and text not in _norm(e.get(who)):
                continue
            key = (e.get(who), e.get("aid") if e.get("aid") is not None else e.get(name), e.get(kind))
            row = rows.setdefault(key, {"type": typ, "who": e.get(who), "name": e.get(name), "aid": e.get("aid"),
                                        "kind": e.get(kind), "pulls": set(), "max_per_pull": 0, "occ": defaultdict(list)})
            phase, start = _phase_of(p, e["t"])
            counted[(key, phase)] += 1
            seen[key] += 1
            row["pulls"].add(p["key"])
            row["max_per_pull"] = max(row["max_per_pull"], seen[key])
            row["occ"][(phase, counted[(key, phase)])].append(round(e["t"] - start, 2))
    out = []
    for row in rows.values():
        shares, inn = [], {}
        for g, keys in grps.items():
            n = sum(1 for k in keys if k in row["pulls"])
            inn[g] = [n, len(keys)]
            if keys:
                shares.append(n / len(keys))
        occ = [{"phase": ph, "nth": nth, "n": len(ts), "median": round(statistics.median(ts), 2),
                "spread": round(max(ts) - min(ts), 2)}
               for (ph, nth), ts in sorted(row["occ"].items(), key=lambda kv: (kv[0][0] is None, kv[0][0] or 0, kv[0][1]))]
        out.append({"type": typ, "who": row["who"], "name": row["name"], "aid": row["aid"], "kind": row["kind"],
                    "in": inn, "max_per_pull": row["max_per_pull"],
                    "score": round(max(shares) - min(shares), 3) if shares else 0.0, "occ": occ})
    out.sort(key=lambda r: (-r["score"], _norm(r["name"]), _norm(r["who"])))
    return out


def cast_table(pulls, grps, text=""):
    """Every enemy cast across the pulls, most different between the groups first."""
    return _table(pulls, grps, "casts", "src", "type", "ability", "cast", text)


def aura_table(pulls, grps, text=""):
    """Every enemy aura (buff/debuff not from players) across the pulls, most different between the groups first."""
    return _table(pulls, grps, "auras", "target", "kind", "aura", "buff", text)


def condition_for(row, occ):
    """The condition a click on a table row's occurrence makes (it fires at that occurrence)."""
    if row["type"] == "cast":
        return {"type": "cast", "ability": row["name"], "aid": row["aid"], "source": row["who"], "kind": row["kind"],
                "nth": occ["nth"], "phase": occ["phase"]}
    return {"type": "buff", "aura": row["name"], "aid": row["aid"], "target": row["who"], "kind": row["kind"],
            "nth": occ["nth"], "phase": occ["phase"]}
