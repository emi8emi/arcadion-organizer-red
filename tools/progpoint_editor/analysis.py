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


def unsolved(doc, raw, pulls, scores):
    """{pull key: [idx of the gated points the pull went past without solving the gate]}."""
    out = {}
    for p in pulls:
        reached = scores.get(p["key"]) or {}
        out[p["key"]] = [g["idx"] for g in pp.unsolved(part_doc(doc, raw, p.get("encounterID")), p,
                                                         max(reached) if reached else None)]
    return out


def phases_missing(pull):
    """True when FFLogs found no phase changes in a pull that plainly had some: only one phase, yet a boss shows up
    after another boss died (it happens to whole reports: FFLogs calls a pull that reached Bahamut a P1 wipe).
    Such a pull would put every later cast in P1 and count as a P1 wipe, so the editor leaves it out."""
    if len(pull.get("phases") or []) > 1:
        return False
    bosses = [s["points"] for s in pull.get("hp") or [] if not s.get("add") and s.get("points")]
    died = [pts[-1][0] for pts in bosses if pts[-1][1] <= 0]
    return any(pts[0][0] > t for t in died for pts in bosses)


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


def point_summary(doc, pulls, scores, grps, unsolved=None):
    """Per point: [fired, pulls] per group, first/last time it fired, in how many pulls it fired before the
    point above it, and for a gated point `gate` = [pulls that solved it, pulls that got there]."""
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
        if pt.get("gate"):
            past = [p["key"] for p in pulls if max(scores.get(p["key"]) or {-1: 0}) >= i]
            out[-1]["gate"] = [sum(1 for k in past if i not in (unsolved or {}).get(k, [])), len(past)]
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


def vague_casters(pulls):
    """In-game ids of casters FFLogs names differently from report to report: the fight's invisible helpers, which
    carry whatever leftover name the log had (\"Alexander\" in one report, \"Bahamut Prime\" in the next)."""
    names = defaultdict(set)
    for p in pulls:
        for c in p.get("casts") or []:
            if c.get("gid") is not None:
                names[c["gid"]].add(c.get("src"))
    return {g for g, n in names.items() if len(n) > 1}


def _table(pulls, grps, events, who, kind, name, typ, text, vague=frozenset(), merge=False):
    """Rows keyed by (who, ability or aura, kind). A vague caster (see vague_casters) is one \"helper\" row whatever
    its name in each report, and its nth is counted among every caster of that ability, as a condition without a
    source counts it. With `merge`, an ability (or aura) is keyed by its name, not its id: variants the game picks
    between (DSR's Great Wyrmsbreath is 27956 or 27957, cast by cast) are one row, its `aids` lists them, and its
    conditions match by name."""
    text = _norm(text)
    rows = {}
    for p in pulls:
        counted = defaultdict(int)              # (row key, phase) -> occurrences so far
        any_who = defaultdict(int)              # (ability, kind, phase) -> occurrences by any caster so far
        seen = defaultdict(int)                 # row key -> occurrences in this pull
        for e in sorted(p.get(events) or [], key=lambda e: e["t"]):
            what = _norm(e.get(name)) if merge or e.get("aid") is None else e.get("aid")
            phase, start = _phase_of(p, e["t"])
            any_who[(what, e.get(kind), phase)] += 1
            helper = e.get("gid") is not None and e["gid"] in vague
            shown = "helper" if helper else e.get(who)
            if text and text not in _norm(e.get(name)) and text not in _norm(shown):
                continue
            key = (("helper", e["gid"]) if helper else e.get(who), what, e.get(kind))
            row = rows.setdefault(key, {"type": typ, "who": shown, "name": e.get(name),
                                        "aid": None if merge else e.get("aid"), "aids": set(),
                                        "kind": e.get(kind), "vague": helper, "pulls": set(), "max_per_pull": 0,
                                        "occ": defaultdict(list)})
            if e.get("aid") is not None:
                row["aids"].add(e["aid"])
            counted[(key, phase)] = any_who[(what, e.get(kind), phase)] if helper else counted[(key, phase)] + 1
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
        out.append({"type": typ, "who": row["who"], "name": row["name"], "aid": row["aid"], "aids": sorted(row["aids"]),
                    "kind": row["kind"],
                    "vague": row["vague"],
                    "in": inn, "max_per_pull": row["max_per_pull"],
                    "score": round(max(shares) - min(shares), 3) if shares else 0.0, "occ": occ})
    out.sort(key=lambda r: (-r["score"], _norm(r["name"]), _norm(r["who"])))
    return out


def cast_table(pulls, grps, text="", merge=False):
    """Every enemy cast across the pulls, most different between the groups first."""
    return _table(pulls, grps, "casts", "src", "type", "ability", "cast", text, vague_casters(pulls), merge)


def aura_table(pulls, grps, text="", merge=False):
    """Every enemy aura (buff/debuff not from players) and every aura enemies put on the party (one \"party\" row per
    aura, counted in waves) across the pulls, most different between the groups first."""
    rows = [{**r, "party": False} for r in _table(pulls, grps, "auras", "target", "kind", "aura", "buff", text,
                                                  merge=merge)]
    rows += [{**r, "party": True} for r in _table(pulls, grps, "party_auras", "target", "kind", "aura", "buff", text,
                                                  merge=merge)]
    rows.sort(key=lambda r: (-r["score"], _norm(r["name"]), _norm(r["who"])))
    return rows


def condition_for(row, occ):
    """The condition a click on a table row's occurrence makes (it fires at that occurrence)."""
    if row["type"] == "cast":
        return {"type": "cast", "ability": row["name"], "aid": row["aid"],
                "source": None if row.get("vague") else row["who"], "kind": row["kind"],
                "nth": occ["nth"], "phase": occ["phase"]}
    if row.get("party"):
        return {"type": "buff", "aura": row["name"], "aid": row["aid"], "party": True, "target": None,
                "kind": row["kind"], "nth": occ["nth"], "phase": occ["phase"]}
    return {"type": "buff", "aura": row["name"], "aid": row["aid"], "target": row["who"], "kind": row["kind"],
            "nth": occ["nth"], "phase": occ["phase"]}
