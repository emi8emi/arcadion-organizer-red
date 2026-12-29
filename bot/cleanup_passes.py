"""Cleanup passes: how often a character got past each prog point tagged `cleanup` (a mechanic people have to clear
reliably), counted from the pulls a scan already has. Seating (`trust.place`) holds a player at the first cleanup
they have not proven. Design: docs/superpowers/specs/2026-12-10-cleanup-passes-design.md."""
TAG = "cleanup"
SAME_PULL_MS = 60_000       # two logs' pulls of one character starting this close are one pull uploaded twice: nobody
#                             gets past a cleanup and pulls again within a minute


def counted_with(doc):
    """What stored counts are valid for: the scoring fingerprint plus which points are cleanups (the fingerprint leaves
    tags out, and a newly tagged cleanup must read as not counted rather than as 0 passes)."""
    from . import progpoints
    tagged = ",".join(str(p["idx"]) for p in doc["points"] if TAG in (p.get("tags") or []))
    return f"{progpoints.fingerprint(doc)}:{tagged}"


def proven(idx, shown, kills, count, cfg):
    """Is the cleanup at `idx` proven? A clear proves every cleanup; so do logs (`shown`, before rust) far enough
    past it, or enough passes (`count`; None = not counted, which proves nothing)."""
    if kills:
        return True
    if shown is not None and shown - idx >= cfg.get("cleanup_proven_distance", 3):
        return True
    return count is not None and count >= cfg.get("cleanup_passes_needed", 3)


def to_count(doc, logs, kills, cfg):
    """idxs of the cleanup points below the logs that only passes can prove, ascending."""
    if logs is None:
        return []
    return [p["idx"] for p in doc["points"]
            if TAG in (p.get("tags") or []) and p["idx"] < logs and not proven(p["idx"], logs, kills, None, cfg)]


def _phase(doc, idx):
    return next((p["phase"] for p in doc["points"] if p["idx"] == idx), None)


def _summary_sees(doc, point):
    """Can a pull's summary alone (phase reached, duration, kill; boss % in a fight without phases) show this point?
    The same fields prog_map._summary_pull builds."""
    kinds = {"phase", "time", "kill"}
    if not any(c["type"] == "phase" for p in doc["points"] for c in p["conditions"]):
        kinds.add("hp")
    seen = [c["type"] in kinds for c in point["conditions"]]
    return bool(seen) and (any(seen) if point.get("mode") == "any" else all(seen))


def _base(doc, idx):
    """The furthest point at or before `idx` a summary can show (-1: none): a pull that ended between it and `idx`
    has exactly this summary, whatever phase it ended in."""
    return max((p["idx"] for p in doc["points"] if p["idx"] <= idx and _summary_sees(doc, p)), default=-1)


def _summary_decides(doc, idx):
    """True when a pull's summary alone shows whether it got past `idx`: the next point is one a summary can show,
    and no point after `idx` that only casts can show belongs to `idx`'s phase (the files are not always in phase
    order: DSR lists a P6 point after P7 Fresh)."""
    after = sorted((p for p in doc["points"] if p["idx"] > idx), key=lambda p: p["idx"])
    phase = _phase(doc, idx)
    return (bool(after) and _summary_sees(doc, after[0])
            and not any(p["phase"] == phase and not _summary_sees(doc, p) for p in after))


def _seen(code, at, times):
    """Is this pull in another log already counted?"""
    return any(c != code and abs(at - t) <= SAME_PULL_MS for c, t in times)


async def count(meter, ctx, char, target, cands, need, known, cache, scored=None, known_ms=None):
    """{cleanup idx: [(code, fight id)]}: up to need[idx] pulls the character was in that got past it, leaving out
    the pulls already stored for it (`known`: {idx: {(code, fight id)}}). Pulls whose summary is already past it count free; then pulls that ended in the cleanup's own phase
    (or that the summary cannot place) are scored, furthest first, until enough passed, one did not (the rest got less far), or `cleanup_score_cap`
    pulls were scored in this call (one fight of a scan; `scored`: {(code, fight id): idx} of pulls already scored,
    such as the scan's best pull, which cost nothing again). A cleanup whose next point starts a new phase is never
    scored: the summary already shows whether a pull got there. New player-list lookups stop at
    `prog_best_pull_candidates` reports, as for the best pull. A pull that starts with one already counted (`known_ms`:
    {idx: [(code, start ms)]}, or `known` ones among `cands`) is the same pull in another log and is skipped."""
    from . import prog_map
    budget = ctx.cfg.get("cleanup_score_cap", 10)
    lookups = ctx.cfg.get("prog_best_pull_candidates", 25)
    scored, summ, inside = dict(scored or {}), {}, {}
    looked = set()

    def summary(f):
        key = id(f)
        if key not in summ:
            if f.get("kill") and f.get("encounterID") in target.final_encounters:
                summ[key] = prog_map.clear_idx(target)
            else:
                s = prog_map.summary_checkpoint(target, f)
                summ[key] = -1 if s is None else s
        return summ[key]

    async def was_in(code, f):
        k = (code, f["id"])
        if k not in inside:
            if code not in cache and code not in looked and len(looked) >= lookups:
                return False                            # out of lookups: not asked, not counted
            looked.add(code)
            inside[k] = bool(await prog_map._actor_ids(meter, code, char, cache) & set(f.get("friendlyPlayers") or []))
        return inside[k]

    def start(p):
        return p[1] + (p[2].get("startTime") or 0)

    out = {}
    for c in sorted(need):
        got = []
        mine = known.get(c, set())
        times = list((known_ms or {}).get(c, ())) + [(p[0], start(p)) for p in cands
                                                    if (p[0], p[2]["id"]) in mine]
        free = sorted((p for p in cands if summary(p[2]) > c and (p[0], p[2]["id"]) not in mine),
                      key=start, reverse=True)
        for p in free:
            code, _, f = p
            if len(got) >= need[c]:
                break
            if not _seen(code, start(p), times) and await was_in(code, f):
                got.append((code, f["id"]))
                times.append((code, start(p)))
        if _summary_decides(target.doc, c):
            out[c] = got
            continue
        base = _base(target.doc, c)
        # ended after the last point a summary shows before the cleanup, or the summary cannot place the pull
        same = sorted((p for p in cands if (p[0], p[2]["id"]) not in mine and summary(p[2]) in (base, -1)),
                      key=lambda p: prog_map.rank_key(p[2], target), reverse=True)
        for p in same:
            code, _, f = p
            if len(got) >= need[c]:
                break
            if _seen(code, start(p), times) or not await was_in(code, f):
                continue
            k = (code, f["id"])
            if k not in scored:
                if budget <= 0:
                    break
                budget -= 1
                scored[k] = await prog_map._full_checkpoint(meter, ctx, char, target, code, f)
            if scored[k] is None or scored[k] <= c:
                break
            got.append(k)
            times.append((code, start(p)))
        out[c] = got
    return out


def from_state(doc, state):
    """{cleanup idx: [(code, fight id)]} from scored pulls (`state["pulls"]`, keys "CODE#id"): a pull got past a
    cleanup when its highest point is beyond it, or it was a kill."""
    cleanups = [p["idx"] for p in doc["points"] if TAG in (p.get("tags") or [])]
    out = {}
    for key, pull in state.get("pulls", {}).items():
        code, _, fid = key.rpartition("#")
        if code == "fflogs-map":                        # the prog map's placeholder, not a pull
            continue
        for c in cleanups:
            if pull.get("kill") or (pull.get("highest") is not None and pull["highest"] > c):
                out.setdefault(c, []).append((code, int(fid)))
    return out


def with_times(passes, state):
    """from_state's passes with each pull's start: {cleanup idx: [(code, fight id, start ms or None)]}, as stored."""
    pulls = state.get("pulls", {})
    return {c: [(code, fid, pulls[f"{code}#{fid}"].get("at") or None) for code, fid in got]
            for c, got in passes.items()}
