"""FFLogs v2 access shared by the timeline page, the editor/scorer CLI and the Discord bot.

Everything here takes a `client` that has one method, `client.query(graphql, variables) -> data dict`, and raises
FFLogsError for failures. `Client` below is a blocking urllib implementation for scripts; the bot wraps its own
async client instead (see prog_scorer.AsyncBridge). Standard library only; nothing here prints or exits.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

TOKEN_URL = "https://www.fflogs.com/oauth/token"
API_URL = "https://www.fflogs.com/api/v2/client"
USER_AGENT = "raid-matchmaking-fflogs-timeline/0.1"
AUTO_ATTACK_NAMES = {"attack", "auto-attack", "auto attack"}

META_QUERY = """
query ($code: String!) {
  reportData { report(code: $code) {
    startTime
    fights { id name startTime endTime kill fightPercentage bossPercentage encounterID }
    masterData { actors { id name type subType gameID } abilities { gameID name } }
  } }
}"""

EVENTS_QUERY = """
query ($code: String!, $start: Float!, $end: Float!, $fights: [Int], $dt: EventDataType, $host: HostilityType,
       $res: Boolean) {
  reportData { report(code: $code) {
    events(startTime: $start, endTime: $end, fightIDs: $fights, dataType: $dt, hostilityType: $host, limit: 10000,
           includeResources: $res) {
      data nextPageTimestamp
    }
  } }
}"""


class FFLogsError(Exception):
    rate_limited = False            # HTTP 429: the hourly point budget is spent, nothing is wrong with the request

    @classmethod
    def status(cls, code, text):
        err = cls(text)
        err.rate_limited = code == 429
        return err


class Client:
    """Minimal FFLogs v2 GraphQL client (client-credentials OAuth)."""

    def __init__(self, client_id, client_secret):
        self.client_id, self.client_secret, self._token = client_id, client_secret, None

    def _request(self, url, body, headers):
        req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT, **headers})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            hint = " (rate limited: wait for the hourly point budget to reset, or pull fewer reports)" \
                if e.code == 429 else ""
            raise FFLogsError.status(e.code, f"HTTP {e.code} from FFLogs{hint}: "
                                     f"{e.read()[:300].decode(errors='replace')}") from e

    def _auth(self):
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        data = self._request(TOKEN_URL, b"grant_type=client_credentials",
                             {"Authorization": f"Basic {basic}",
                              "Content-Type": "application/x-www-form-urlencoded"})
        self._token = data["access_token"]

    def query(self, query, variables):
        if self._token is None:
            self._auth()
        data = self._request(API_URL, json.dumps({"query": query, "variables": variables}).encode(),
                             {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        if data.get("errors"):
            raise FFLogsError("; ".join(e.get("message", "?") for e in data["errors"]))
        return data["data"]


def parse_report_ref(text):
    """'https://www.fflogs.com/reports/CODE#fight=12' or 'CODE' -> (code, fight or None)."""
    m = re.search(r"reports/([A-Za-z0-9]{16})", text) or re.fullmatch(r"([A-Za-z0-9]{16})", text.strip())
    if not m:
        raise FFLogsError("That does not look like an FFLogs report URL or 16-character code.")
    f = re.search(r"fight=(\w+)", text)
    return m.group(1), (f.group(1) if f else None)


def fetch_events(client, code, fight, data_type, hostility, resources=False):
    """All events of one type for one fight, following pagination. `resources` adds the target's HP etc. to each
    event (FFLogs leaves it out otherwise)."""
    out, start = [], fight["startTime"]
    while start is not None:
        page = client.query(EVENTS_QUERY, {"code": code, "start": start, "end": fight["endTime"],
                                           "fights": [fight["id"]], "dt": data_type, "host": hostility,
                                           "res": resources})
        ev = page["reportData"]["report"]["events"]
        out += ev["data"]
        start = ev.get("nextPageTimestamp")
    return out


def fetch_windows(client, code, fight, data_type, hostility, windows=None, resources=False):
    """fetch_events, optionally limited to absolute-ms [start, end] windows inside the fight."""
    if not windows:
        return fetch_events(client, code, fight, data_type, hostility, resources)
    out = []
    for start, end in windows:
        out += fetch_events(client, code, {"id": fight["id"], "startTime": start, "endTime": end}, data_type,
                            hostility, resources)
    return out


def pick_fight(fights, wanted):
    pulls = [f for f in fights if f.get("encounterID")]
    if not pulls:
        raise FFLogsError("This report has no boss pulls.")
    if wanted in (None, "last"):
        return pulls[-1]
    try:
        n = int(wanted)
    except ValueError:
        raise FFLogsError(f"Fight must be a number or 'last', not '{wanted}'.") from None
    for f in fights:
        if f["id"] == n:
            return f
    raise FFLogsError(f"No fight {n} in this report. Use --list to see them.")


def _hp(ev):
    """(hitPoints, maxHitPoints) of the event's target, from whichever field FFLogs filled in."""
    res = ev.get("targetResources") or {}
    hp = ev.get("hitPoints", res.get("hitPoints"))
    mx = ev.get("maxHitPoints", res.get("maxHitPoints"))
    return hp, mx


def fetch_meta(client, code):
    return client.query(META_QUERY, {"code": code})["reportData"]["report"]


AURA_KINDS = {"applybuff": "apply", "applydebuff": "apply", "removebuff": "remove", "removedebuff": "remove"}
PLAYER_TYPES = {"Player", "Pet"}
PARTY_WAVE_S = 2.0      # party auras of one id and kind this close to the first one are the same mechanic (one event)


def build_fight(client, code, meta, fight, keep_autos=False, all_enemies=False, need_casts=True, need_hp=True,
                windows=None, need_auras=False, need_deaths=False, need_party_auras=False):
    """Fetch one fight's enemy casts and enemy HP series (plus, when asked, enemy auras, party deaths and the
    buffs/debuffs enemies or the fight put on the party).
    `meta` comes from fetch_meta. `windows` ([(start_ms, end_ms)]) limits the event download; times stay relative
    to the pull start. With `all_enemies`, small enemies are kept too and flagged `add`."""
    actors = {a["id"]: a for a in meta["masterData"]["actors"]}
    abilities = {a["gameID"]: a["name"] for a in meta["masterData"]["abilities"]}
    t0 = fight["startTime"]

    def name(aid):
        return actors.get(aid, {}).get("name") or f"#{aid}"

    casts = []
    for ev in (fetch_windows(client, code, fight, "Casts", "Enemies", windows) if need_casts else []):
        if ev.get("type") not in ("begincast", "cast"):
            continue
        ability = abilities.get(ev.get("abilityGameID")) or ev.get("ability", {}).get("name") \
            or f"Unknown {ev.get('abilityGameID')}"
        if not keep_autos and ability.lower() in AUTO_ATTACK_NAMES:
            continue
        casts.append({"t": round((ev["timestamp"] - t0) / 1000, 2), "src": name(ev.get("sourceID")),
                      "gid": actors.get(ev.get("sourceID"), {}).get("gameID"),     # in-game id: the same in every report
                      "ability": ability, "aid": ev.get("abilityGameID"), "type": ev["type"],
                      "dur": round((ev.get("duration") or 0) / 1000, 2)})
    casts.sort(key=lambda c: c["t"])

    # Enemy HP: every player hit on an enemy carries the target's HP; keep the last sample per second.
    series, max_hp = {}, {}
    for ev in (fetch_windows(client, code, fight, "DamageDone", "Friendlies", windows, resources=True)
               if need_hp else []):
        tid = ev.get("targetID")
        hp, mx = _hp(ev)
        if tid not in actors or not hp and hp != 0 or not mx:
            continue
        t = round((ev["timestamp"] - t0) / 1000, 2)
        pts = series.setdefault(tid, {})
        pts[int(t)] = [t, round(hp / mx * 100, 2)]
        max_hp[tid] = max(max_hp.get(tid, 0), mx)
    biggest = max(max_hp.values(), default=0)
    hp_series = []
    for tid, pts in series.items():
        add = max_hp[tid] < biggest * 0.05
        if add and not all_enemies:                                 # skip small adds
            continue
        hp_series.append({"name": name(tid), "id": tid, "max": max_hp[tid], "add": add,
                          "points": [pts[k] for k in sorted(pts)]})
    hp_series.sort(key=lambda s: s["points"][0][0])

    extra = {}
    if need_auras:   # buffs/debuffs on enemies, except the ones players put there (DoTs, raid debuffs, mitigation)
        auras = []
        for dt in ("Buffs", "Debuffs"):
            for ev in fetch_windows(client, code, fight, dt, "Enemies", windows):
                kind = AURA_KINDS.get(ev.get("type"))
                if kind is None or actors.get(ev.get("sourceID"), {}).get("type") in PLAYER_TYPES:
                    continue
                aid = ev.get("abilityGameID")
                auras.append({"t": round((ev["timestamp"] - t0) / 1000, 2),
                              "aura": abilities.get(aid) or f"Unknown {aid}", "aid": aid,
                              "target": name(ev.get("targetID")), "kind": kind})
        extra["auras"] = sorted(auras, key=lambda a: a["t"])
    if need_party_auras:   # auras enemies (or the fight itself) put on players: one event per wave, not per player
        waves, last = [], {}
        events = [ev for dt in ("Buffs", "Debuffs") for ev in fetch_windows(client, code, fight, dt, "Friendlies", windows)]
        for ev in sorted(events, key=lambda e: e["timestamp"]):
            kind = AURA_KINDS.get(ev.get("type"))
            if kind is None or actors.get(ev.get("sourceID"), {}).get("type") in PLAYER_TYPES:
                continue
            aid, t = ev.get("abilityGameID"), round((ev["timestamp"] - t0) / 1000, 2)
            w = last.get((aid, kind))
            if w is None or t - w["t"] > PARTY_WAVE_S:
                w = {"t": t, "aura": abilities.get(aid) or f"Unknown {aid}", "aid": aid, "target": "party",
                     "kind": kind, "_who": set()}
                waves.append(w)
                last[(aid, kind)] = w
            w["_who"].add(ev.get("targetID"))
        extra["party_auras"] = [{**{k: v for k, v in w.items() if k != "_who"}, "players": len(w["_who"])}
                                for w in waves]
    if need_deaths:
        extra["deaths"] = [{"t": round((ev["timestamp"] - t0) / 1000, 2), "name": name(ev.get("targetID"))}
                           for ev in fetch_windows(client, code, fight, "Deaths", "Friendlies", windows)
                           if ev.get("type") == "death"]

    return {**extra, "code": code, "fight": fight["id"], "title": fight["name"], "kill": bool(fight.get("kill")),
            "bossPercentage": fight.get("bossPercentage"), "duration": (fight["endTime"] - t0) / 1000,
            "encounterID": fight.get("encounterID"), "reportStart": meta.get("startTime"),
            "casts": casts, "hp": hp_series}


def _load_env():
    """Load FFLOGS_* from a .env in the current folder, next to the script, or one level up.
    Plain KEY=VALUE parser (no python-dotenv needed); real environment variables win."""
    here = Path(__file__).resolve().parent
    for d in (Path.cwd(), here, here.parent):
        f = d / ".env"
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.removeprefix("export ").strip()
            os.environ.setdefault(k, v.strip().strip("'\""))
