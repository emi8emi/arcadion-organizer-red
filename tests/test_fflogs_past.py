"""/fflogs test of a party that was already played: the link gives the fight and the times, the search does the rest."""
from datetime import datetime, timedelta, timezone

import pytest

from bot import fflogs_past, fflogs_test, prog_queue
from bot.db import parse_iso
from conftest import NOW, player, run_async
from test_fflogs_test import open_setup, ready                               # noqa: F401 (fixture)
from test_prog_queue import UP_TO, Logs, ms, pulls                           # noqa: F401 (fixture)

URL = "https://www.fflogs.com/reports/AbCdEfGh12345678"
CODE = "AbCdEfGh12345678"
T0 = NOW - timedelta(hours=10)                                               # when the report starts
OURS, OTHERS = [1, 2, 3, 4, 5, 6], [1, 11, 12, 13, 14, 15]                   # actor 1 is the tester in both


def fight(i, minute, length=5, players=OURS, enc=1074):
    return {"id": i, "encounterID": enc, "startTime": minute * 60_000, "endTime": (minute + length) * 60_000,
            "friendlyPlayers": players}


class Report:
    def __init__(self, fights, tester="Me Alt"):
        self.fights, self.tester = fights, tester

    async def query(self, q, v):
        assert v == {"code": CODE}
        actors = [{"id": i, "name": f"P {i}", "type": "Player", "server": "Exodus"} for i in range(2, 16)]
        return {"reportData": {"report": {"startTime": ms(T0), "fights": self.fights, "masterData": {
            "actors": [{"id": 1, "name": self.tester, "type": "Player", "server": "Exodus"}, *actors]}}}}


def read(ctx, fights, url=URL, **kw):
    ctx.fflogs = Report(fights, **kw)
    return run_async(fflogs_past.read_past(ctx, 1, url))


def minutes(past):
    return [(t - T0).total_seconds() / 60 for t in (past.start, past.end)]


def test_the_link_gives_the_fight_and_the_times(ctx, ready):                 # noqa: F811
    past, problem = read(ctx, [fight(1, 0), fight(2, 10), fight(3, 30)])
    assert problem is None and (past.code, past.fight_id) == (CODE, 1) and minutes(past) == [0, 35]


EVENING = [fight(1, 0), fight(2, 10), fight(3, 120), fight(4, 130), fight(5, 140, players=OTHERS)]


@pytest.mark.parametrize("link,span", [
    (URL + "?type=damage-done&fight=2", [0, 15]),                            # before a break of over an hour
    (URL + "#fight=3", [120, 135]),                                          # not the next group's pull
    (URL, [140, 145]),                                                       # no pull named: the last party
])
def test_a_log_with_several_parties_uses_the_linked_one(ctx, ready, link, span):     # noqa: F811
    assert minutes(read(ctx, EVENING, link)[0]) == span


@pytest.mark.parametrize("fights,url,kw,says", [
    ([], "https://example.com/x", {}, "doesn't look like a log link"),
    ([fight(1, 0, enc=9)], URL, {}, "no pulls of a fight I can check"),
    ([fight(1, 0), fight(2, 10, enc=9)], URL + "?fight=2", {}, "isn't of a fight I can check"),
    ([fight(1, 0)], URL, {"tester": "Some One"}, "None of your linked characters"),
    ([fight(1, -8 * 24 * 60)], URL, {}, "more than 7 days ago"),
])
def test_links_that_cannot_be_used_say_why(ctx, ready, fights, url, kw, says):       # noqa: F811
    past, problem = read(ctx, fights, url, **kw)
    assert past is None and says in problem


def test_a_log_that_cannot_be_opened(ctx, ready):                            # noqa: F811
    class Down:
        async def query(self, q, v):
            raise RuntimeError("no permission")
    ctx.fflogs = Down()
    assert "couldn't open" in run_async(fflogs_past.read_past(ctx, 1, URL))[1]


def labels(view):
    return [c.label for c in view.children if hasattr(c, "label")]


def past_setup(ctx, code=CODE):
    """A setup with 🕘 Already played filled in: members 1 to 4, three hours ago."""
    _, view = open_setup(ctx)
    view.set_members({"2": "Pal 2", "3": "Pal 3", "4": "Pal 4"})
    start = datetime.fromtimestamp(int(NOW.timestamp()), timezone.utc) - timedelta(hours=3)
    view.past = fflogs_past.Past(code, 1, start, start + timedelta(hours=1))
    view.fight_id = 1
    view.sync()
    return view


def test_the_setup_switches_to_the_played_party_and_back(ctx, ready):        # noqa: F811
    _, view = open_setup(ctx)
    assert "🕘 Already played" in labels(view)
    modal = fflogs_test.PastModal(view)
    modal.link._value = URL
    ctx.fflogs = Report([fight(1, 0)])
    run_async(modal.on_submit(player(1)))
    assert view.past.code == CODE and view.render().startswith("🕘 **FFLogs test of a party you already played**")
    assert "▶ Look it up" in labels(view) and not any(getattr(c, "placeholder", "") == "Fight" for c in view.children)
    assert list(view.members) == ["1"]                                       # the log fills nobody in
    run_async(view.toggle_past(player(1)))
    assert view.past is None and "▶ Starting now" in labels(view)


def test_a_bad_link_is_explained_in_the_setup(ctx, ready):                   # noqa: F811
    _, view = open_setup(ctx)
    modal = fflogs_test.PastModal(view)
    modal.link._value = "nope"
    run_async(modal.on_submit(player(1)))
    assert view.past is None and "doesn't look like a log link" in view.render()


def look_it_up(ctx, view, pulls):                                            # noqa: F811
    """Press ▶ and run the search; the stand-in FFLogs lists report R for everyone."""
    ctx.now = lambda: NOW
    inside = ms(view.past.start + timedelta(minutes=20))
    for name in ("Me Main", "Pal 2", "Pal 3", "Pal 4"):
        pulls[name] = [(inside, UP_TO(5))]
    ctx.fflogs = Logs(view.past.end, ctx)
    it = player(1)
    run_async(view.go(it))
    pid = ctx.db.conn.execute("SELECT MAX(party_id) FROM fflogs_tests").fetchone()[0]
    run_async(prog_queue.run_jobs(ctx))
    return it, pid


def test_looking_it_up_searches_the_time_it_was_played_right_away(ctx, ready, pulls):       # noqa: F811
    view = past_setup(ctx, code="R")
    it, pid = look_it_up(ctx, view, pulls)
    assert it.response.edits[0]["content"] == ("🔎 Looking for the log now. I'll post the result in <#600> in a few "
                                               "minutes.")
    party = ctx.db.party(pid)
    assert (parse_iso(party["started_utc"]), parse_iso(party["ended_utc"])) == (view.past.start, view.past.end)
    row = ctx.db.party_fflogs(pid)
    assert (row["reached_idx"], row["expected_found"]) == (5, 4)
    assert "This is the log the tester linked." in prog_queue.notice_text(ctx, pid)
    assert ctx.db.open_fflogs_test(1) is None
    assert ctx.db.conn.execute("SELECT COUNT(*) FROM play_log").fetchone()[0] == 0


def test_the_result_says_when_the_search_missed_the_linked_log(ctx, ready, pulls):          # noqa: F811
    _, pid = look_it_up(ctx, past_setup(ctx), pulls)
    assert f"didn't find the log the tester linked: <{URL}>" in prog_queue.notice_text(ctx, pid)
