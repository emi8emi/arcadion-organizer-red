"""Measure what an FFLogs lookup costs in API points, so the lookups can be sized against the hourly budget.

FFLogs spends points per GraphQL request and reports the running total with `rateLimitData` (asking is free).
`MeteredLogs` wraps the client, asks for that total after every request and files the difference under the kind of
request it was. `measure_registration` runs the same lookup a newly verified character gets and reports the result.
Points other users of the same API client spend in the meantime are counted too, so measure when nothing else runs.
"""
import time
from collections import defaultdict
from types import SimpleNamespace

from . import prog_lookup, progscore

KINDS = (("recentReports", "report list"), ("masterData", "report info (players, pulls)"),
         ("events(", "pull events (casts, hp)"), ("phaseTransitions", "phases"))


def kind_of(graphql):
    return next((name for needle, name in KINDS if needle in graphql), "other")


class MeteredLogs:
    def __init__(self, client):
        self.client = client
        self.calls, self.points = defaultdict(int), defaultdict(float)
        self.limit, self.spent_before, self.last = None, None, None
        self.cache_hits = 0

    async def start(self):
        self.limit, self.last, _ = await self.client.rate_limit()
        self.spent_before = self.last

    async def query(self, graphql, variables):
        data = await self.client.query(graphql, variables)
        kind = kind_of(graphql)
        _, spent, _ = await self.client.rate_limit()
        self.calls[kind] += 1
        self.points[kind] += max(0.0, (spent or 0) - (self.last or 0))
        self.last = spent
        return data

    @property
    def total(self):
        return sum(self.points.values())


async def measure_registration(ctx, char, fights, pulls, scan, kill_pulls=5):
    """Run the registration lookup for one character and fight list, from scratch, and report what it cost.
    Nothing is stored, so `char` can be any FFLogs character (needs "name", "world", "fflogs_id" (may be None))."""
    metered = MeteredLogs(ctx.fflogs)
    await metered.start()
    probe = SimpleNamespace(db=ctx.db, cfg=ctx.cfg, now=ctx.now, fflogs=metered)
    began = time.monotonic()
    reports = await prog_lookup.list_reports(probe, char, scan)
    per_fight = []
    for fight, doc in fights:
        before = metered.total
        state, chosen = await prog_lookup.lookup_fight(probe, char, doc, reports, pulls, kill_pulls, persist=False)
        per_fight.append({"fight": fight["short_name"] or fight["name"],
                          "in_list": prog_lookup.pull_count(reports, doc["encounter_id"]), "chosen": chosen,
                          "pulls": len(state["pulls"]), "points": metered.total - before,
                          "highest": (state["highest"] or {}).get("name")})
    return {"calls": dict(metered.calls), "points_by_kind": dict(metered.points), "total": metered.total,
            "limit": metered.limit, "codes": len(reports), "per_fight": per_fight, "seconds": time.monotonic() - began}


def lines(result, registrations=150):
    total, limit = result["total"], result["limit"]
    out = [f"**FFLogs cost of one registration: {total:.0f} points**"
           + (f" (budget {limit:.0f} points per hour)" if limit else "")]
    out += [f"• {kind}: {result['calls'][kind]} request(s), {pts:.0f} points"
            for kind, pts in sorted(result["points_by_kind"].items(), key=lambda kv: -kv[1])]
    out.append(f"Listed {result['codes']} newest report(s); took {result['seconds']:.0f} s.")
    for f in result["per_fight"]:
        out.append(f"• {f['fight']}: {f['in_list']} pull(s) in the list, {f['chosen']} chosen, {f['pulls']} read "
                   f"(best: {f['highest'] or 'none'}), {f['points']:.0f} points")
    if limit and total:
        per_hour = limit / total
        out.append(f"At this cost about {per_hour:.0f} registrations fit in one hour, so {registrations} registrations "
                   f"would take about {registrations / per_hour:.1f} hour(s) of the whole budget. This character "
                   "may be heavier or lighter than most: measure a few.")
    return out


LIST_FIGHTS = """
query ($name: String!, $server: String!, $region: String!, $enc: Int!, $limit: Int!) {
  characterData { character(name: $name, serverSlug: $server, serverRegion: $region) {
    recentReports(limit: $limit) { data { code startTime fights(encounterID: $enc, killType: Encounters) {
      kill fightPercentage lastPhase } } }
  } }
}"""
LIST_FIGHTS_ID = """
query ($id: Int!, $enc: Int!, $limit: Int!) {
  characterData { character(id: $id) {
    recentReports(limit: $limit) { data { code startTime fights(encounterID: $enc, killType: Encounters) {
      kill fightPercentage lastPhase } } }
  } }
}"""


LIST_ALL = """
query ($name: String!, $server: String!, $region: String!, $limit: Int!) {
  characterData { character(name: $name, serverSlug: $server, serverRegion: $region) {
    recentReports(limit: $limit) { data { code startTime fights(killType: Encounters) {
      encounterID kill fightPercentage lastPhase } } }
  } }
}"""
LIST_ALL_ID = """
query ($id: Int!, $limit: Int!) {
  characterData { character(id: $id) {
    recentReports(limit: $limit) { data { code startTime fights(killType: Encounters) {
      encounterID kill fightPercentage lastPhase } } }
  } }
}"""


async def measure_list_all(ctx, char, sizes):
    """The same list with the pulls of EVERY encounter in one query (filtered by us afterwards). Rows like
    measure_list's, with fight 'all encounters' and the number of different encounters seen."""
    metered = MeteredLogs(ctx.fflogs)
    await metered.start()
    rows = []
    for size in sizes:
        before = metered.total
        if char["fflogs_id"]:
            query, variables = LIST_ALL_ID, {"id": int(char["fflogs_id"]), "limit": size}
        else:
            query, variables = LIST_ALL, {"name": char["name"], "server": char["world"].lower(), "limit": size,
                                          "region": ctx.cfg.get("lodestone_region", "na").upper()}
        data = await metered.query(query, variables)
        found = ((data or {}).get("characterData") or {}).get("character")
        reports = ((found or {}).get("recentReports") or {}).get("data") or []
        pulls = [p for r in reports for p in (r.get("fights") or [])]
        rows.append({"fight": "all encounters", "size": size, "listed": len(reports),
                     "with_pulls": sum(1 for r in reports if r.get("fights")), "pulls": len(pulls),
                     "top_phase": max((p.get("lastPhase") or 0 for p in pulls), default=0),
                     "kill": any(p.get("kill") for p in pulls), "points": metered.total - before,
                     "encounters": len({p.get("encounterID") for p in pulls})})
    return rows


async def measure_list(ctx, char, fights, sizes=(30, 60, 90)):
    """What does one list of the newest N reports cost when each report carries its pulls of one fight
    (kill, lastPhase, fightPercentage)? One query per size and fight; returns rows with the points, the number of
    reports with pulls, the number of pulls, the highest phase and whether there was a kill."""
    metered = MeteredLogs(ctx.fflogs)
    await metered.start()
    rows = []
    for fight, doc in fights:
        for size in sizes:
            before = metered.total
            if char["fflogs_id"]:
                variables = {"id": int(char["fflogs_id"]), "enc": doc["encounter_id"], "limit": size}
                query = LIST_FIGHTS_ID
            else:
                variables = {"name": char["name"], "server": char["world"].lower(), "enc": doc["encounter_id"],
                             "limit": size, "region": ctx.cfg.get("lodestone_region", "na").upper()}
                query = LIST_FIGHTS
            data = await metered.query(query, variables)
            found = ((data or {}).get("characterData") or {}).get("character")
            reports = ((found or {}).get("recentReports") or {}).get("data") or []
            pulls = [p for r in reports for p in (r.get("fights") or [])]
            rows.append({"fight": fight["short_name"] or fight["name"], "size": size, "listed": len(reports),
                         "with_pulls": sum(1 for r in reports if r.get("fights")), "pulls": len(pulls),
                         "top_phase": max((p.get("lastPhase") or 0 for p in pulls), default=0),
                         "kill": any(p.get("kill") for p in pulls), "points": metered.total - before})
    rows += await measure_list_all(ctx, char, sizes)
    return {"rows": rows, "limit": metered.limit}


def list_lines(result):
    out = ["**FFLogs cost of listing reports with their pulls of one fight**"
           + (f" (budget {result['limit']:.0f} points per hour)" if result["limit"] else "")]
    for r in result["rows"]:
        out.append(f"• {r['fight']}, newest {r['size']}: {r['points']:.0f} points; {r['listed']} listed, "
                   f"{r['with_pulls']} with pulls ({r['pulls']} pulls), top phase {r['top_phase']}"
                   + (f", {r['encounters']} different encounters" if "encounters" in r else "")
                   + (", cleared" if r["kill"] else ""))
    return out
