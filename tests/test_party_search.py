"""The party-end FFLogs search: which reports cover a party, and split fights."""
from datetime import datetime, timedelta, timezone

from bot import prog_scorer, progscore
from conftest import run_async
from test_prog_map import use_files
from test_progscore import add_char

T0 = datetime(2026, 11, 2, 22, 0, tzinfo=timezone.utc)


def ms(dt):
    return int(dt.timestamp() * 1000)


class Reports:
    """Lists one character's reports, newest first, in pages of `limit`."""
    def __init__(self, reports):
        self.reports, self.pages = reports, 0

    async def query(self, q, v):
        self.pages += 1
        start = (v["page"] - 1) * v["limit"]
        page = self.reports[start:start + v["limit"]]
        return {"characterData": {"character": {"recentReports": {
            "data": page, "has_more_pages": start + v["limit"] < len(self.reports)}}}}


def report(code, start, end):
    return {"code": code, "startTime": ms(start), "endTime": ms(end)}


def test_a_report_that_started_hours_before_the_party_is_read(ctx):
    add_char(ctx)
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()
    ctx.fflogs = Reports([
        report("NEXT", T0 + timedelta(hours=3), T0 + timedelta(hours=4)),       # after the party
        report("EVENING", T0 - timedelta(hours=3), T0 + timedelta(hours=2)),    # one log for the whole evening
        report("AFTERNOON", T0 - timedelta(hours=6), T0 - timedelta(hours=4)),  # ended before the party
        report("OLD", T0 - timedelta(days=3), T0 - timedelta(days=3, hours=-2)),
    ])
    codes = run_async(progscore.window_codes(ctx, char, T0, T0 + timedelta(hours=1, minutes=30)))
    assert codes == ["EVENING"]


def test_an_unknown_character_is_not_found_not_an_outage(ctx):
    add_char(ctx)
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()

    class Nobody:
        async def query(self, q, v):
            return {"characterData": {"character": None}}
    ctx.fflogs = Nobody()
    try:
        run_async(progscore.window_codes(ctx, char, T0, T0 + timedelta(hours=1)))
        raised = None
    except progscore.CharacterNotFound as e:
        raised = e
    assert raised is not None


def test_a_split_fight_scores_the_pulls_of_every_part(ctx, tmp_path, monkeypatch):
    targets = use_files(ctx, tmp_path, "M12S")
    t = targets["M12S"]
    add_char(ctx)
    char = ctx.db.conn.execute("SELECT * FROM characters").fetchone()
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(t.fight_id))
    seen = []

    async def fake(async_query, pdoc, state, name, encounter, **kw):
        seen.append(encounter)
        top = max(p["idx"] for p in pdoc["points"])                     # each part reaches its last point
        pt = next(p for p in pdoc["points"] if p["idx"] == top)
        prog_scorer.record_pull(state, "REP", {"id": encounter, "kill": False},
                                {"highest": {**pt, "t": 1.0}, "reached": [{"idx": top}]}, at=ms(T0))
        return state
    monkeypatch.setattr(prog_scorer, "score_player_async", fake)
    ctx.fflogs = Reports([])                                            # the scorer is faked; never asked
    state = run_async(progscore.score_reports(ctx, char, doc, t.fight_id, ["REP"]))
    assert sorted(seen) == [104, 105]
    door = state["pulls"]["REP#104"]
    second = state["pulls"]["REP#105"]
    assert door["highest"] == 3 and second["highest"] >= 7                 # (7, or the clear point the sync adds)
    assert set(range(4)) <= set(second["reached"])                      # the door counts as reached in part two
