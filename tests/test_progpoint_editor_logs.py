"""tools/progpoint_editor/logs.py: finding public pulls, downloading them once, and the FFLogs budget."""
import pytest

from bot.fflogs_api import FFLogsError
from tools.progpoint_editor import logs

RAW = {"encounter": "UWU", "fflogs": {"encounters": [{"id": 1074, "zone": 59}, {"id": 1061, "zone": 43}],
                                      "difficulty": 0}}


def fight(fid, enc=1074, kill=False, last=2, secs=300, diff=100):
    return {"id": fid, "encounterID": enc, "difficulty": diff, "kill": kill, "lastPhase": last,
            "fightPercentage": 0.0 if kill else 50.0, "bossPercentage": 10.0, "startTime": 0, "endTime": secs * 1000}


class FakeFinder:
    """reports(zoneID, page) answers from {zone: [[report, ...] per page]}."""

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def query(self, graphql, variables):
        self.calls.append(dict(variables))
        zone_pages = self.pages.get(variables["zone"], [])
        page = zone_pages[variables["page"] - 1] if variables["page"] <= len(zone_pages) else []
        return {"reportData": {"reports": {"data": page, "has_more_pages": variables["page"] < len(zone_pages)}}}


def test_find_keeps_only_this_fights_encounters_and_difficulty():
    raw = {**RAW, "fflogs": {**RAW["fflogs"], "difficulty": 100}}
    c = FakeFinder({59: [[{"code": "A" * 16, "fights": [fight(1), fight(2, enc=9999), fight(3, diff=10),
                                                         {"id": 4, "encounterID": 0}]}]]})
    got = logs.find_pulls(c, raw, logs.FindSpec(per_report=9), skip=set())
    assert [g["key"] for g in got] == ["A" * 16 + "#1"]
    assert got[0]["url"] == "https://www.fflogs.com/reports/" + "A" * 16 + "#fight=1"
    assert {v["zone"] for v in c.calls} == {59, 43}


def test_find_filters_kills_wipes_and_ended_in_phase():
    c = FakeFinder({59: [[{"code": "B" * 16, "fights": [fight(1, kill=True, last=5), fight(2, last=3),
                                                         fight(3, last=2), fight(4, last=3, secs=20)]}]]})
    keys = lambda spec: [g["fight"] for g in logs.find_pulls(c, RAW, spec, set())]
    assert keys(logs.FindSpec(kind="kills", per_report=9)) == [1]
    assert keys(logs.FindSpec(kind="wipes", per_report=9)) == [2, 3, 4]
    assert keys(logs.FindSpec(kind="wipes", ended_in=3, min_seconds=60, per_report=9)) == [2]


def test_find_caps_pulls_per_report_and_stops_at_want():
    reports = [{"code": c * 16, "fights": [fight(i) for i in range(1, 6)]} for c in "CDEF"]
    c = FakeFinder({59: [reports[:2], reports[2:]]})
    got = logs.find_pulls(c, RAW, logs.FindSpec(per_report=2, want=5), set())
    assert [g["key"] for g in got] == ["C" * 16 + "#1", "C" * 16 + "#2", "D" * 16 + "#1", "D" * 16 + "#2",
                                       "E" * 16 + "#1"]


def test_find_skips_cached_keys():
    c = FakeFinder({59: [[{"code": "G" * 16, "fights": [fight(1), fight(2)]}]]})
    got = logs.find_pulls(c, RAW, logs.FindSpec(), skip={"G" * 16 + "#1"})
    assert [g["fight"] for g in got] == [2]


META = {"startTime": 5, "fights": [{"id": 7, "name": "The Ultima Weapon", "startTime": 0, "endTime": 60_000,
                                    "kill": True, "fightPercentage": 0.01, "bossPercentage": 0.01,
                                    "encounterID": 1074},
                                   {"id": 8, "name": "Trash", "startTime": 0, "endTime": 1, "encounterID": 0}],
        "masterData": {"actors": [], "abilities": []}}


class FakeDownloader:
    def __init__(self):
        self.calls = []

    def query(self, graphql, variables):
        self.calls.append(graphql)
        if "masterData" in graphql:
            return {"reportData": {"report": META}}
        if "phaseTransitions" in graphql:
            return {"reportData": {"report": {
                "phases": [{"encounterID": 1074, "phases": [{"id": 1, "name": "Garuda"}, {"id": 2, "name": "Ifrit"}]}],
                "fights": [{"id": 7, "phaseTransitions": [{"id": 1, "startTime": 0}, {"id": 2, "startTime": 30_000}]}]}}}
        return {"reportData": {"report": {"events": {"data": [], "nextPageTimestamp": None}}}}


def test_download_builds_a_full_pull_and_the_cache_round_trips(tmp_path):
    c = FakeDownloader()
    pull = logs.download_pull(c, "H" * 16, 7, {})
    assert pull["key"] == "H" * 16 + "#7" and pull["kill"] is True and pull["lastPhase"] == 2
    assert pull["phases"][1] == {"id": 2, "name": "Ifrit", "t": 30.0}
    assert {"auras", "deaths", "hp", "casts"} <= set(pull)
    cache = logs.Cache(tmp_path, "UWU")
    cache.put(pull)
    assert cache.has(pull["key"]) and cache.get(pull["key"]) == pull
    assert [p["key"] for p in logs.Cache(tmp_path, "UWU").all()] == [pull["key"]]
    cache.drop(pull["key"])
    assert not cache.has(pull["key"]) and cache.all() == []


def test_pulls_in_report_lists_this_fights_pulls():
    assert logs.pulls_in_report(META, RAW) == [7]


def test_parse_report_url():
    assert logs.parse_report_url("https://www.fflogs.com/reports/" + "K" * 16 + "#fight=9") == ("K" * 16, 9)
    assert logs.parse_report_url("K" * 16) == ("K" * 16, None)
    with pytest.raises(FFLogsError):
        logs.parse_report_url("nope")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_budget_blocks_above_own_limit_and_above_75_percent_of_fflogs():
    clock = Clock()
    b = logs.Budget(limit=10, clock=clock)
    b.record(6)
    b.check()
    b.record(5)
    with pytest.raises(logs.BudgetExceeded):
        b.check()
    clock.now += 3601                                    # a rolling hour
    b.check()
    assert b.spent() == 0
    b.record(1, spent_this_hour=2800, limit_per_hour=3600)
    with pytest.raises(logs.BudgetExceeded, match="bot"):
        b.check()


def test_ignore_bot_budget_only_stops_on_fflogs_refusal():
    b = logs.Budget(limit=1, ignore_bot=True)
    b.record(50, spent_this_hour=3500, limit_per_hour=3600)
    b.check()

    class Refusing:
        def query(self, graphql, variables):
            raise FFLogsError("HTTP 429 from FFLogs (rate limited)")
    with pytest.raises(FFLogsError, match="429"):
        logs.MeteredClient(Refusing(), b).query("query { x }", {})


def test_metered_client_strips_rate_limit_data_and_records_cost():
    seen = []

    class Inner:
        def query(self, graphql, variables):
            seen.append(graphql)
            return {"x": 1, "rateLimitData": {"pointsSpentThisHour": 100, "limitPerHour": 3600,
                                              "currentRequest": {"total": 2.5}}}
    b = logs.Budget(limit=600)
    assert logs.MeteredClient(Inner(), b).query("query { x }", {}) == {"x": 1}
    assert "rateLimitData" in seen[0] and seen[0].rstrip().endswith("}")
    assert b.spent() == 2.5 and b.fflogs == (100, 3600)


def test_the_bot_share_guard_lifts_when_fflogs_hour_resets():
    clock = Clock()
    b = logs.Budget(limit=600, clock=clock)
    b.record(1, spent_this_hour=2800, limit_per_hour=3600, reset_in=600)
    with pytest.raises(logs.BudgetExceeded):
        b.check()
    clock.now += 601
    b.check()


def test_find_asks_for_the_archive_status_and_skips_archived_reports():
    archived = {"code": "H" * 16, "archiveStatus": {"isArchived": True, "isAccessible": False}, "fights": [fight(1)]}
    open_ = {"code": "I" * 16, "archiveStatus": {"isArchived": False, "isAccessible": True}, "fights": [fight(1)]}
    c = FakeFinder({59: [[archived, open_, {"code": "J" * 16, "fights": [fight(1)]}]]})
    got = logs.find_pulls(c, RAW, logs.FindSpec(), set())
    assert [g["code"] for g in got] == ["I" * 16, "J" * 16]
    assert "archiveStatus { isAccessible }" in logs.REPORTS_QUERY
