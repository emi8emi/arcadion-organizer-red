"""The FFLogs cost tool, the rate limit read, and the verified prog handed to the solver."""
from datetime import timedelta

import pytest

from bot import apicost, prog_scorer, progscore
from bot.solver_io import build_signups
from conftest import NOW, run_async
from test_prog_queue import UP_TO, ms
from test_progscore import add_char, make_state, synced
from test_prog_map import full  # noqa: F401  (the scripted full scorer, used by every scan here)

COST = {"recentReports": 2, "masterData": 5, "events(": 1}


class Metered:
    """FFLogs stand-in that charges points per request kind, like the real API."""
    def __init__(self, now):
        self.spent, self.now = 100.0, now

    async def rate_limit(self):
        return 3600.0, self.spent, 1200

    async def query(self, q, v):
        self.spent += next((c for k, c in COST.items() if k in q), 0)
        fights = [{"id": 1, "encounterID": 1074, "kill": False, "lastPhase": 3, "fightPercentage": 40.0},
                  {"id": 2, "encounterID": 1074, "kill": False, "lastPhase": 4, "fightPercentage": 20.0},
                  {"id": 3, "encounterID": 9999, "kill": False, "lastPhase": 1, "fightPercentage": 90.0}]
        return {"characterData": {"character": {"recentReports": {
            "data": [{"code": f"R{i}", "startTime": ms(self.now - timedelta(hours=i + 1)), "fights": fights}
                     for i in range(3)], "has_more_pages": False}}}}

    async def identity(self, **kw):
        return None


@pytest.fixture
def scorer(monkeypatch):
    async def fake(async_query, doc, state, name, encounter, reports=None, **kw):     # the party-end path
        await async_query("query { reportData { report { masterData { actors { id } } } } }", {"n": name})
        state.update(make_state(doc, [UP_TO(4)]))
        prog_scorer.refresh_highest(state)
        return state
    monkeypatch.setattr(prog_scorer, "score_player_async", fake)

    def player_pulls(client, code, name, encounter, server=None):
        client.query("query { reportData { report { masterData { actors { id } } } } }", {"c": code})
        return {"startTime": 0}, [{"id": i, "startTime": i, "kill": False, "name": "Ultima"} for i in (1, 2)]

    def score_pull(client, code, meta, fight, doc):
        client.query("query { reportData { report { events(x) { data } } } }", {"f": fight["id"]})
        top = 3 + fight["id"]
        pt = next(p for p in doc["points"] if p["idx"] == top)
        return {"highest": {"idx": top, "phase": pt["phase"], "name": pt["name"], "t": 1.0},
                "reached": [{"idx": i} for i in range(top + 1)]}
    monkeypatch.setattr(prog_scorer, "player_pulls", player_pulls)
    monkeypatch.setattr(prog_scorer, "score_pull", score_pull)


def test_kinds_are_told_apart():
    assert apicost.kind_of("{ recentReports }") == "report list"
    assert apicost.kind_of("{ masterData }").startswith("report info")
    assert apicost.kind_of("{ nothing }") == "other"


def scan_setup(ctx, tmp_path):
    from test_prog_map import ANN, ScriptedLogs, fpull, use_files
    use_files(ctx, tmp_path, "TEA", "M9S")
    ctx.fflogs = ScriptedLogs(kills={101: {"totalKills": 2, "ranks": []}}, reports=[("R1", 3000, 59), ("R2", 2000, 62)],
                              fights={"R1": [fpull(1, 1075, 2, 50.0)]}, actors={"R1": ANN})
    return ctx.fflogs


def test_the_cost_of_a_scan_is_measured_per_kind(ctx, tmp_path):
    logs = scan_setup(ctx, tmp_path)
    char = {"id": None, "name": "Ann Tank", "world": "Exodus", "fflogs_id": None}
    result = run_async(apicost.measure_scan(ctx, char))
    assert result["scan"].points == len(logs.queries) == 5     # kills, one list page, pulls, players, full scoring
    assert result["scan"].by_kind == {"kills": 1, "report list": 1, "report pulls": 1, "players": 1, "other": 1}
    assert result["limit"] == 3600
    text = "\n".join(apicost.lines(result, registrations=150))
    assert "FFLogs cost of one registration: 5 points" in text and "registrations fit in one hour" in text
    assert "TEA" in text and "M9S: cleared" in text
    assert ctx.db.conn.execute("SELECT count(*) AS n FROM character_progress").fetchone()["n"] == 0


def test_the_rate_limit_is_read_from_rate_limit_data(monkeypatch):
    from bot.fflogs import FFLogsClient
    client = FFLogsClient.__new__(FFLogsClient)

    async def fake_query(self, q, v):
        assert "rateLimitData" in q
        return {"rateLimitData": {"limitPerHour": 3600, "pointsSpentThisHour": 12.5, "pointsResetIn": 900}}
    monkeypatch.setattr(FFLogsClient, "query", fake_query)
    assert run_async(client.rate_limit()) == (3600, 12.5, 900)


def test_the_solver_gets_the_reached_prog_next_to_the_scores_without_changing_the_selected_prog(ctx, make_run):
    from conftest import SLOT, fill_one_party
    from bot.solver_io import fingerprint
    synced(ctx)
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT, prog=2)
    add_char(ctx, uid=1, name="Ann Tank", fflogs_id=900)
    before = build_signups(ctx.db, run, ctx.cfg)[0]
    assert all(p["scores"]["verified_prog"] is None for p in before["players"])
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(run["fight_id"]))
    progscore.store_reached(ctx, char, doc, make_state(doc, [UP_TO(9)]))
    after = build_signups(ctx.db, run, ctx.cfg)[0]
    ann = next(p for p in after["players"] if p["id"] == "1")
    assert ann["scores"]["verified_prog"] == 9
    assert fingerprint(after) == fingerprint(before)                     # passive for the solver
    assert ann["prog"] == 2                                              # the selected prog stays their max


def test_an_archived_report_is_skipped_not_retried_forever(ctx, monkeypatch):
    from bot.fflogs_api import FFLogsError
    synced(ctx)
    ctx.fflogs = Metered(NOW)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()
    doc = progscore.load_doc(ctx.cfg, ctx.db.fights()[0])
    seen = []

    async def fake(async_query, doc_, state, name, encounter, reports=None, **kw):
        seen.append(list(reports))
        if "OLD" in reports:
            raise FFLogsError("FFLogs rejected the request: This report has been archived.")
        state.update(make_state(doc_, [UP_TO(4)]))
        prog_scorer.refresh_highest(state)
        return state
    monkeypatch.setattr(prog_scorer, "score_player_async", fake)
    state, _ = run_async(progscore.score_character(ctx, char, doc, codes=["NEW", "OLD", "MID"]))
    assert seen == [["NEW", "OLD", "MID"], ["NEW"], ["OLD"], ["MID"]]
    assert state["pulls"]
    run_async(progscore.score_character(ctx, char, doc, codes=["OLD"]))          # only an archived report: no error
    with pytest.raises(FFLogsError):
        async def boom(*a, **k):
            raise FFLogsError("down")
        monkeypatch.setattr(prog_scorer, "score_player_async", boom)
        run_async(progscore.score_character(ctx, char, doc, codes=["A", "B"]))


def test_apicost_command_measures_any_character_and_stores_nothing(ctx, tmp_path):
    from bot import handlers
    from conftest import organizer
    scan_setup(ctx, tmp_path)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    for who in ("Nobody Here", "ann tank"):                         # not registered, then registered
        it = organizer()
        run_async(handlers.debug_apicost(ctx, it, who, "Exodus"))
        assert "FFLogs cost of one registration" in it.text
    for table in ("prog_scores", "character_progress", "character_scans"):
        assert ctx.db.conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0


def test_the_list_probe_reports_points_phases_and_kills(ctx):
    from bot import handlers
    from bot.prog_queue import scoreable_fights
    from conftest import organizer

    class Listing(Metered):
        async def query(self, q, v):
            self.spent += 1 + v["limit"] / 10
            return {"characterData": {"character": {"recentReports": {"data": [
                {"code": "A", "startTime": 1, "fights": [{"kill": False, "fightPercentage": 40, "lastPhase": 3},
                                                         {"kill": False, "fightPercentage": 20, "lastPhase": 4}]},
                {"code": "B", "startTime": 2, "fights": []}]}}}}
    synced(ctx)
    ctx.fflogs = Listing(NOW)
    char = {"id": None, "name": "Ann Tank", "world": "Exodus", "fflogs_id": None}
    result = run_async(apicost.measure_list(ctx, char, scoreable_fights(ctx), sizes=(30, 90)))
    assert [r["size"] for r in result["rows"]] == [30, 90, 30, 90]               # per fight, then all encounters
    assert result["rows"][2]["fight"] == "all encounters" and result["rows"][2]["encounters"] == 1
    assert result["rows"][0]["points"] == pytest.approx(4) and result["rows"][1]["points"] == pytest.approx(10)
    assert result["rows"][0]["top_phase"] == 4 and result["rows"][0]["with_pulls"] == 1 and result["rows"][0]["pulls"] == 2
    it = organizer()
    run_async(handlers.debug_apilist(ctx, it, "Ann Tank", "Exodus", "30,60"))
    assert "top phase 4" in it.text
    it = organizer()
    run_async(handlers.debug_apilist(ctx, it, "Ann Tank", "Exodus", "500"))
    assert "Sizes" in it.text


def test_cost_meter_adds_current_request():
    from bot.prog_map import CostMeter

    class Logs:
        costs = [1.5, 2.0]

        async def query(self, q, v):
            assert q.rstrip().endswith("rateLimitData { currentRequest } }")
            return {"x": 1, "rateLimitData": {"currentRequest": {"total": self.costs.pop(0)}}}
    meter = CostMeter(Logs())
    first = run_async(meter.query("{ characterData { character(id: 1) { id } } }", {}))
    run_async(meter.query("query ($id: Int!) { reportData { report(code: $id) { code } } }", {}))
    assert meter.total == 3.5 and "rateLimitData" not in first
    assert meter.by_kind == {"other": 3.5}
