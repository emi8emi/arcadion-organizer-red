"""The registration lookup: choosing the furthest pulls from the cheap list, then reading only those."""
import pytest

from bot import prog_lookup, prog_scorer, progscore
from bot.fflogs_api import FFLogsError
from conftest import NOW, run_async
from test_progscore import add_char, synced

ENC = 1074


def fight(i, phase, pct, kill=False, enc=ENC):
    return {"id": i, "encounterID": enc, "kill": kill, "lastPhase": phase, "fightPercentage": pct}


def test_the_furthest_pulls_of_the_fight_are_picked_best_first():
    reports = [{"code": "A", "fights": [fight(1, 2, 50), fight(2, 4, 60), fight(9, 7, 1, enc=1)]},
               {"code": "B", "fights": [fight(1, 4, 30), fight(2, 1, 90)]}]
    assert prog_lookup.pick_pulls(reports, ENC, cap=2) == {"B": {1}, "A": {2}}      # phase 4: 30 % beats 60 %
    assert prog_lookup.pick_pulls(reports, ENC, cap=10) == {"B": {1, 2}, "A": {1, 2}}
    assert prog_lookup.pick_pulls(reports, 12345) == {}
    assert prog_lookup.pull_count(reports, ENC) == 4


def test_a_kill_comes_first_and_limits_how_much_is_read():
    reports = [{"code": "A", "fights": [fight(i, 3, 50) for i in range(10)] + [fight(11, 5, 0, kill=True)]},
               {"code": "B", "fights": [fight(1, 5, 0, kill=True), fight(2, 5, 0, kill=True)]}]
    picks = prog_lookup.pick_pulls(reports, ENC, cap=30, kills=2)
    assert sum(len(v) for v in picks.values()) == 2 and all(f in (1, 2, 11) for v in picks.values() for f in v)
    second = prog_lookup.pick_pulls(reports, ENC, cap=3, kills=2, skip_kills=True)
    assert second == {"A": {0, 1, 2}}


@pytest.fixture
def reads(monkeypatch):
    """Records which pulls were read; `inside` = (code, fight id) pairs the character was in."""
    log, inside, archived = [], set(), set()

    def player_pulls(client, code, name, encounter, server=None):
        if code in archived:
            raise FFLogsError("FFLogs rejected the request: This report has been archived.")
        return {"startTime": 0}, [{"id": i, "startTime": i, "kill": i >= 10, "name": "Ultima"}
                                  for c, i in sorted(inside) if c == code]

    def score_pull(client, code, meta, f, doc):
        log.append((code, f["id"]))
        top = 18 if f["kill"] else 4
        pt = next(p for p in doc["points"] if p["idx"] == top)
        return {"highest": {"idx": top, "phase": pt["phase"], "name": pt["name"], "t": 1.0},
                "reached": [{"idx": i} for i in range(top + 1)]}
    monkeypatch.setattr(prog_scorer, "player_pulls", player_pulls)
    monkeypatch.setattr(prog_scorer, "score_pull", score_pull)
    return log, inside, archived


class Quiet:
    async def query(self, q, v):
        raise AssertionError("the stubs make no requests")


def setup(ctx):
    synced(ctx)
    ctx.fflogs = Quiet()
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()
    return char, progscore.load_doc(ctx.cfg, ctx.db.fights()[0])


def test_only_the_picked_pulls_the_character_was_in_are_read_and_stored(ctx, reads):
    log, inside, _ = reads
    char, doc = setup(ctx)
    inside.update({("A", 2), ("A", 3), ("B", 1)})
    reports = [{"code": "A", "fights": [fight(1, 4, 50), fight(2, 4, 40), fight(3, 4, 30)]},
               {"code": "B", "fights": [fight(1, 4, 10), fight(2, 1, 90)]}]
    state, chosen = run_async(prog_lookup.lookup_fight(ctx, char, doc, reports, cap=3))
    assert chosen == 3 and sorted(log) == [("A", 2), ("A", 3), ("B", 1)]          # fight 1 of A: not picked
    assert progscore.load_state(ctx.db, char["id"], ENC)["highest"]["idx"] == 4
    log.clear()
    run_async(prog_lookup.lookup_fight(ctx, char, doc, reports, cap=3))
    assert log == []                                                               # nothing is downloaded twice


def test_a_kill_the_character_was_not_in_falls_back_to_their_own_best_pulls(ctx, reads):
    log, inside, _ = reads
    char, doc = setup(ctx)
    inside.update({("A", 1)})                                                      # in a phase-4 wipe, not the kill
    reports = [{"code": "A", "fights": [fight(1, 4, 20), fight(10, 5, 0, kill=True)]}]
    state, _ = run_async(prog_lookup.lookup_fight(ctx, char, doc, reports, cap=5, persist=False))
    assert log == [("A", 1)] and state["highest"]["idx"] == 4
    log.clear()
    inside.add(("A", 10))                                                          # now they were in the kill
    state, _ = run_async(prog_lookup.lookup_fight(ctx, char, doc, reports, cap=5, persist=False))
    assert log == [("A", 10)] and state["highest"]["idx"] == 18


def test_archived_reports_are_skipped_and_nothing_is_stored_when_not_persisting(ctx, reads):
    log, inside, archived = reads
    char, doc = setup(ctx)
    inside.update({("A", 1), ("B", 1)})
    archived.add("A")
    reports = [{"code": "A", "fights": [fight(1, 4, 20)]}, {"code": "B", "fights": [fight(1, 3, 20)]}]
    state, _ = run_async(prog_lookup.lookup_fight(ctx, char, doc, reports, persist=False))
    assert log == [("B", 1)]
    assert ctx.db.conn.execute("SELECT count(*) AS n FROM prog_scores").fetchone()["n"] == 0


def test_the_list_query_asks_for_the_encounter_phase_and_percentage(ctx):
    seen = []

    class Logs:
        async def query(self, q, v):
            seen.append((q, v))
            return {"characterData": {"character": {"recentReports": {"data": [{"code": "A", "fights": []}]}}}}
    ctx.fflogs = Logs()
    char = {"id": None, "name": "Ann Tank", "world": "Exodus", "fflogs_id": None}
    assert run_async(prog_lookup.list_reports(ctx, char, 500)) == [{"code": "A", "fights": []}]
    q, v = seen[0]
    assert v["limit"] == 100 and v["server"] == "exodus" and "lastPhase" in q and "encounterID" in q
    with pytest.raises(FFLogsError):
        class Missing:
            async def query(self, q, v):
                return {"characterData": {"character": None}}
        ctx.fflogs = Missing()
        run_async(prog_lookup.list_reports(ctx, char, 30))
