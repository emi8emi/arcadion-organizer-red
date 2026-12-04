"""Measure what an FFLogs lookup costs in API points, so the lookups can be sized against the hourly budget.

FFLogs spends points per GraphQL request and reports the running total with `rateLimitData` (asking is free).
`MeteredLogs` wraps the client, asks for that total after every request and files the difference under the kind of
request it was. `measure_registration` runs the same lookup a newly verified character gets and reports the result.
Points other users of the same API client spend in the meantime are counted too, so measure when nothing else runs.
"""
import time
from collections import defaultdict
from types import SimpleNamespace

from . import progscore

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


async def measure_registration(ctx, char, fights, want, scan):
    """Run the registration lookup for one character and fight list, from scratch. Returns a dict of results.
    It stores the scores like a real registration (reached prog only ever goes up)."""
    metered = MeteredLogs(ctx.fflogs)
    await metered.start()
    cached = SimpleNamespace(db=ctx.db, cfg=ctx.cfg, now=ctx.now, fflogs=progscore.CachedLogs(metered))
    began = time.monotonic()
    codes = await progscore.recent_codes(cached, char, scan, 0)
    per_fight = []
    for fight, doc in fights:
        before = metered.total
        ctx.db.conn.execute("DELETE FROM prog_scores WHERE character_id = ? AND encounter = ?",
                            (char["id"], doc["encounter_id"]))       # a fresh character, like a registration
        ctx.db.conn.commit()
        state, looked = await progscore.score_for_fight(cached, char, doc, codes, want)
        if state is not None:
            progscore.store_reached(cached, char, doc, state)
        per_fight.append({"fight": fight["short_name"] or fight["name"], "looked": looked,
                          "with_pulls": progscore.reports_with_pulls(state) if state else 0,
                          "pulls": len(state["pulls"]) if state else 0, "points": metered.total - before})
    return {"calls": dict(metered.calls), "points_by_kind": dict(metered.points), "total": metered.total,
            "limit": metered.limit, "codes": len(codes), "per_fight": per_fight, "seconds": time.monotonic() - began}


def lines(result, registrations=150):
    total, limit = result["total"], result["limit"]
    out = [f"**FFLogs cost of one registration: {total:.0f} points**"
           + (f" (budget {limit:.0f} points per hour)" if limit else "")]
    out += [f"• {kind}: {result['calls'][kind]} request(s), {pts:.0f} points"
            for kind, pts in sorted(result["points_by_kind"].items(), key=lambda kv: -kv[1])]
    out.append(f"Listed {result['codes']} newest report(s); took {result['seconds']:.0f} s.")
    for f in result["per_fight"]:
        out.append(f"• {f['fight']}: looked at {f['looked']} report(s), {f['with_pulls']} had pulls "
                   f"({f['pulls']} pulls scored), {f['points']:.0f} points")
    if limit and total:
        per_hour = limit / total
        out.append(f"At this cost about {per_hour:.0f} registrations fit in one hour, so {registrations} registrations "
                   f"would take about {registrations / per_hour:.1f} hour(s) of the whole budget. This character "
                   "may be heavier or lighter than most: measure a few.")
    return out
