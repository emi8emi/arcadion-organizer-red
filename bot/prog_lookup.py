"""The registration lookup: one cheap list of a character's newest reports (with every pull's encounter, phase and
boss %), then only the furthest pulls of each fight are read in detail.

FFLogs charges the list about 1 point per report however many pulls it carries, while reading a report's players
costs 3 points and a pull's events about 4. So the list is used to choose: a kill (when the character was in it) or
else the furthest `cap` pulls of the highest phase reached. The scorer then reads only those pulls.
"""
import asyncio
import copy

from . import prog_scorer, progpoints, progscore
from .fflogs_api import FFLogsError

LIST_ALL = """
query ($name: String!, $server: String!, $region: String!, $limit: Int!) {
  characterData { character(name: $name, serverSlug: $server, serverRegion: $region) {
    recentReports(limit: $limit) { data { code startTime fights(killType: Encounters) {
      id encounterID kill fightPercentage lastPhase } } }
  } }
}"""
LIST_ALL_ID = """
query ($id: Int!, $limit: Int!) {
  characterData { character(id: $id) {
    recentReports(limit: $limit) { data { code startTime fights(killType: Encounters) {
      id encounterID kill fightPercentage lastPhase } } }
  } }
}"""


async def list_reports(ctx, char, size):
    """[{code, startTime, fights: [{id, encounterID, kill, fightPercentage, lastPhase}]}] newest first (at most 100)."""
    size = max(1, min(int(size), 100))
    if char["fflogs_id"]:
        query, variables = LIST_ALL_ID, {"id": int(char["fflogs_id"]), "limit": size}
    else:
        query, variables = LIST_ALL, {"name": char["name"], "server": char["world"].lower(), "limit": size,
                                      "region": ctx.cfg.get("lodestone_region", "na").upper()}
    data = await ctx.fflogs.query(query, variables)
    found = ((data or {}).get("characterData") or {}).get("character")
    if not found:
        raise FFLogsError(f"Character {char['name']} not found on FFLogs.")
    return found["recentReports"]["data"] or []


def _rank(fight):
    pct = fight.get("fightPercentage")
    return (bool(fight.get("kill")), fight.get("lastPhase") or 0, -(100.0 if pct is None else pct))


def pull_count(reports, encounter_id):
    return sum(1 for r in reports for f in r.get("fights") or [] if f.get("encounterID") == encounter_id)


def pick_pulls(reports, encounter_id, cap=30, kills=5, skip_kills=False):
    """{report code: {fight ids}}: the furthest pulls of this encounter, best first. Kills come first, and when
    there are any only `kills` pulls are chosen (a kill already is the top). `skip_kills` is for the second round,
    when the character turned out not to be in any of the kills."""
    cands = [(r["code"], f) for r in reports for f in r.get("fights") or [] if f.get("encounterID") == encounter_id
             and f.get("id") is not None and not (skip_kills and f.get("kill"))]
    cands.sort(key=lambda c: _rank(c[1]), reverse=True)
    picks = {}
    has_kill = bool(cands) and bool(cands[0][1].get("kill"))
    if has_kill:
        cands = [c for c in cands if c[1].get("kill")]
    for code, f in cands[:kills if has_kill else cap]:
        picks.setdefault(code, set()).add(f["id"])
    return picks


def score_selected(client, doc, state, name, encounter, picks, server=None, checkpoint=None):
    """Score only the picked pulls (the ones the character was in) into `state`. Blocking: run in a thread.
    Pulls already in the state are not downloaded again; archived reports are skipped."""
    for code, ids in picks.items():
        if all("reached" in state["pulls"].get(f"{code}#{i}", {}) for i in ids):
            continue
        try:
            meta, fights = prog_scorer.player_pulls(client, code, name, encounter, server)
        except FFLogsError as e:
            if progscore.is_unreadable_report(e):
                continue
            raise
        for f in fights:
            if f["id"] in ids and "reached" not in state["pulls"].get(f"{code}#{f['id']}", {}):
                prog_scorer.record_pull(state, code, f, prog_scorer.score_pull(client, code, meta, f, doc),
                                        (meta.get("startTime") or 0) + f["startTime"])
                state["encounter_name"] = state.get("encounter_name") or f.get("name") or ""
        state["tags"] = progpoints.tag_report(doc, state["pulls"].values(), (3, 5))
        if checkpoint:
            checkpoint(state)


def _start_state(ctx, char, doc, persist):
    enc = doc["encounter_id"]
    state = progscore.load_state(ctx.db, char["id"], enc) if persist else None
    if state is not None:
        try:
            prog_scorer.check_state(state, doc, char["name"], enc)
        except progscore.ScorerError:                       # prog points edited, or the character was renamed
            state = None
    return state or prog_scorer.new_state(doc, char["name"], enc)


async def lookup_fight(ctx, char, doc, reports, cap=30, kills=5, persist=True):
    """Read the furthest pulls of one fight from `reports` (see list_reports) into the character's state.
    Returns (state, number of pulls chosen)."""
    enc = doc["encounter_id"]
    state = _start_state(ctx, char, doc, persist)
    loop = asyncio.get_running_loop()
    bridge = prog_scorer.AsyncBridge(ctx.fflogs.query, loop)
    save = (lambda st: loop.call_soon_threadsafe(progscore.save_state, ctx.db, char["id"], enc,
                                                 copy.deepcopy(st), ctx.now())) if persist else None
    chosen = 0
    for skip_kills in (False, True):
        picks = pick_pulls(reports, enc, cap, kills, skip_kills)
        if not picks:
            break
        chosen += sum(len(v) for v in picks.values())
        await asyncio.to_thread(score_selected, bridge, doc, state, char["name"], enc, picks,
                                char["world"].lower(), save)
        if skip_kills or not any(f.get("kill") for r in reports for f in r.get("fights") or []
                                 if f.get("encounterID") == enc) or any(p["kill"] for p in state["pulls"].values()):
            break                                           # a kill was read, or there was none to read
    if persist:
        progscore.save_state(ctx.db, char["id"], enc, state, ctx.now())
    return state, chosen
