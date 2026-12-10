"""Getting pulls for the editor: find public pulls of a fight, download them once, cache them, and keep the FFLogs
spending in check (the editor shares the bot's client id and its 3600 points/hour)."""
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from bot import fflogs_api, prog_scorer
from bot.fflogs_api import FFLogsError

REPORTS_QUERY = """
query ($zone: Int!, $page: Int!) {
  reportData { reports(zoneID: $zone, limit: 25, page: $page) {
    has_more_pages
    data { code archiveStatus { isAccessible } fights { id encounterID difficulty kill lastPhase fightPercentage bossPercentage startTime endTime } }
  } }
}"""
BOT_SHARE = 0.75          # stop when FFLogs says this much of the hourly limit is spent (the bot needs the rest)


def report_url(code, fight):
    return f"https://www.fflogs.com/reports/{code}#fight={fight}"


def pull_key(code, fight):
    return f"{code}#{fight}"


# ---------------------------------------------------------------- budget

class BudgetExceeded(Exception):
    pass


class Budget:
    """What the editor spent in the last hour, and FFLogs' own counter for the client (bot included)."""

    def __init__(self, limit=600, ignore_bot=False, clock=time.time):
        self.limit, self.ignore_bot, self.clock = limit, ignore_bot, clock
        self.costs = deque()                     # (time, points)
        self.fflogs = None                       # (points spent this hour, limit per hour)
        self.fflogs_until = 0.0                  # when FFLogs' hour resets: the reading is stale after that
        self.lock = threading.Lock()

    def record(self, cost, spent_this_hour=None, limit_per_hour=None, reset_in=None):
        with self.lock:
            now = self.clock()
            self.costs.append((now, float(cost or 0)))
            if spent_this_hour is not None and limit_per_hour:
                self.fflogs = (float(spent_this_hour), float(limit_per_hour))
                self.fflogs_until = now + (float(reset_in) if reset_in is not None else 3600.0)

    def spent(self):
        with self.lock:
            cutoff = self.clock() - 3600
            while self.costs and self.costs[0][0] < cutoff:
                self.costs.popleft()
            return round(sum(c for _, c in self.costs), 2)

    def check(self):
        if self.ignore_bot:
            return
        if self.spent() >= self.limit:
            raise BudgetExceeded(f"The editor spent {self.spent():g} of its {self.limit:g} points this hour "
                                 "(raise --budget, or start it with --ignore-bot-budget).")
        if self.fflogs and self.clock() < self.fflogs_until and self.fflogs[0] >= BOT_SHARE * self.fflogs[1]:
            raise BudgetExceeded(f"FFLogs says {self.fflogs[0]:g} of {self.fflogs[1]:g} points are spent this hour; "
                                 "the rest is left for the bot (start with --ignore-bot-budget to use it anyway).")

    def as_dict(self):
        return {"spent": self.spent(), "limit": self.limit, "ignore_bot": self.ignore_bot,
                "fflogs": list(self.fflogs) if self.fflogs else None}


class MeteredClient:
    """Wraps an FFLogs client: checks the budget before each request and records what it cost."""

    def __init__(self, client, budget):
        self.client, self.budget = client, budget

    def query(self, graphql, variables):
        self.budget.check()
        body = graphql.rstrip()
        data = self.client.query(body[:-1] + " rateLimitData { pointsSpentThisHour limitPerHour pointsResetIn currentRequest } }",
                                 variables)
        data = dict(data or {})
        rl = data.pop("rateLimitData", None) or {}
        cur = rl.get("currentRequest")
        cost = float((cur.get("total") if isinstance(cur, dict) else cur) or 0)
        self.budget.record(cost, rl.get("pointsSpentThisHour"), rl.get("limitPerHour"), rl.get("pointsResetIn"))
        return data


# ---------------------------------------------------------------- cache

class Cache:
    """One JSON file per pull under <root>/<short>/."""

    def __init__(self, root, short):
        self.dir = Path(root) / short
        self.backup_dir = self.dir / "backups"

    def _path(self, key):
        return self.dir / (key.replace("#", "_") + ".json")

    def has(self, key):
        return self._path(key).is_file()

    def get(self, key):
        return json.loads(self._path(key).read_text(encoding="utf-8"))

    def put(self, pull):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(pull["key"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(pull, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path(pull["key"]))

    def drop(self, key):
        self._path(key).unlink(missing_ok=True)

    def all(self):
        if not self.dir.is_dir():
            return []
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.dir.glob("*.json"))]


# ---------------------------------------------------------------- finding pulls

@dataclass
class FindSpec:
    kind: str = "both"            # kills | wipes | both
    ended_in: int | None = None   # last phase of the pull
    per_report: int = 2
    min_seconds: float = 0
    want: int = 20
    max_pages: int = 4            # a page of 25 reports costs ~26 points


def targets_of(raw):
    return [(int(e["id"]), int(e["zone"])) for e in (raw.get("fflogs") or {}).get("encounters") or []]


def difficulty_of(raw):
    return int((raw.get("fflogs") or {}).get("difficulty") or 0)


def _matches(raw, f):
    diff = difficulty_of(raw)
    return f.get("encounterID") in {e for e, _ in targets_of(raw)} and (not diff or f.get("difficulty") == diff)


def find_pulls(client, raw, spec, skip):
    """Pulls of this fight in recent public reports, newest reports first: [{key, code, fight, encounterID, kill,
    lastPhase, fightPercentage, seconds, url}]. About 26 points per page of 25 reports. Archived reports are left
    out: FFLogs shows them only to subscribers, so they cannot be downloaded."""
    out = []
    zones = list(dict.fromkeys(z for _, z in targets_of(raw)))
    for zone in zones:
        for page in range(1, spec.max_pages + 1):
            rep = client.query(REPORTS_QUERY, {"zone": zone, "page": page})["reportData"]["reports"]
            for r in rep.get("data") or []:
                if (r.get("archiveStatus") or {}).get("isAccessible") is False:
                    continue
                taken = 0
                for f in r.get("fights") or []:
                    if taken >= spec.per_report or len(out) >= spec.want:
                        break
                    if not _matches(raw, f):
                        continue
                    kill = bool(f.get("kill"))
                    secs = ((f.get("endTime") or 0) - (f.get("startTime") or 0)) / 1000
                    if (spec.kind == "kills" and not kill) or (spec.kind == "wipes" and kill):
                        continue
                    if spec.ended_in is not None and f.get("lastPhase") != spec.ended_in:
                        continue
                    if secs < spec.min_seconds or pull_key(r["code"], f["id"]) in skip:
                        continue
                    out.append({"key": pull_key(r["code"], f["id"]), "code": r["code"], "fight": f["id"],
                                "encounterID": f["encounterID"], "kill": kill, "lastPhase": f.get("lastPhase"),
                                "fightPercentage": f.get("fightPercentage"), "seconds": round(secs, 1),
                                "url": report_url(r["code"], f["id"])})
                    taken += 1
                if len(out) >= spec.want:
                    return out
            if not rep.get("has_more_pages"):
                break
    return out


def parse_report_url(text):
    """(code, fight id or None) from an FFLogs report URL or code."""
    code, fight = fflogs_api.parse_report_ref(text)
    return code, (int(fight) if fight and str(fight).isdigit() else None)


def pulls_in_report(meta, raw):
    """Fight ids of this fight's pulls in a report (the report meta has no difficulty, so encounter ids only)."""
    ids = {e for e, _ in targets_of(raw)}
    return [f["id"] for f in meta.get("fights") or [] if f.get("encounterID") in ids]


# ---------------------------------------------------------------- downloading

def download_pull(client, code, fight_id, metas):
    """One pull with everything the editor shows: casts, every enemy's HP, auras (on enemies, and on the party from non-players),
    deaths, phases."""
    meta = metas.get(code) or fflogs_api.fetch_meta(client, code)
    metas[code] = meta
    f = next((x for x in meta.get("fights") or [] if x["id"] == fight_id), None)
    if f is None:
        raise FFLogsError(f"Report {code} has no fight {fight_id}.")
    phases = prog_scorer.fetch_phases(client, code, f)
    d = fflogs_api.build_fight(client, code, meta, f, all_enemies=True, need_auras=True, need_deaths=True,
                                 need_party_auras=True)
    d.update(key=pull_key(code, fight_id), phases=phases, lastPhase=phases[-1]["id"] if phases else None,
             fightPercentage=f.get("fightPercentage"), url=report_url(code, fight_id),
             label=f"{code} #{fight_id}")
    return d
