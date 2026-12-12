"""Fallback progress when FFLogs can't say: players' "furthest checkpoint" answers, stale FFLogs data, and the
notice when FFLogs stops answering."""
from datetime import timedelta

import pytest

from bot import handlers, reminders
from bot.dashboard import detail_text
from bot.fflogs import FFLogsError
from bot.prog_check import report_lines
from bot.views import FurthestSelect, open_rating
from bot.votes import party_furthest, submit_furthest
from conftest import NOW, organizer, player, run_async
from test_holdbacks import add_reached
from test_votes import ENDED, at, two_parties


def answer(ctx, who, party, idx):
    return submit_furthest(ctx, who, party, idx)


def test_the_most_common_answer_wins_and_disagreement_is_marked_mixed(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    assert party_furthest(ctx.db, pa) is None
    assert answer(ctx, 1, pa, 4) == (True, "")
    assert party_furthest(ctx.db, pa) == {"idx": 4, "counts": {4: 1}, "trust": "single"}
    answer(ctx, 3, pa, 4)
    assert party_furthest(ctx.db, pa)["trust"] == "agreed"
    answer(ctx, 4, pa, 6)
    far = party_furthest(ctx.db, pa)
    assert far == {"idx": 4, "counts": {4: 2, 6: 1}, "trust": "mixed"}          # the majority, but flagged
    answer(ctx, 5, pa, 6)
    assert party_furthest(ctx.db, pa)["idx"] == 4                                 # a tie goes to the lower checkpoint
    answer(ctx, 1, pa, 6)                                                         # changing your answer replaces it
    assert party_furthest(ctx.db, pa)["counts"] == {4: 1, 6: 3} and party_furthest(ctx.db, pa)["idx"] == 6
    assert "not part of this fight" in answer(ctx, 1, pa, 999)[1]
    assert "not in that party" in answer(ctx, 9, pa, 4)[1]
    at(clock, "2026-11-20T00:00")
    assert "window closed" in answer(ctx, 1, pa, 4)[1]


def test_the_wrap_up_has_a_progress_dropdown_that_keeps_the_other_answers(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)

    async def scenario():
        it = player(1)
        await open_rating(ctx, it, pa)
        view = it.response.sent[0]["view"]
        sel = [c for c in view.children if isinstance(c, FurthestSelect)]
        assert len(sel) == 1 and 1 <= len(sel[0].options) <= 25 and sel[0].row == 1
        pick = player(1)
        sel[0]._values = [sel[0].options[3].value]
        await sel[0].callback(pick)
        text = pick.response.edits[-1]["content"]
        assert "✅ Saved." in text and "Furthest point you reported" in text
        await view.children[0].callback(player(1))                                 # the other answers are independent
        assert ctx.db.wrapup(pa, 1)["reached_idx"] == int(sel[0].options[3].value)
        again = player(1)
        await open_rating(ctx, again, pa)
        redo = [c for c in again.response.sent[0]["view"].children if isinstance(c, FurthestSelect)][0]
        assert [o.default for o in redo.options].count(True) == 1
    run_async(scenario())


def test_the_dashboard_shows_the_party_value_and_flags_mixed_answers(ctx, make_run, clock):
    from bot.dashboard import collect
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    for who, idx in ((1, 4), (3, 4), (4, 7)):
        answer(ctx, who, pa, idx)
    day = ctx.db.conn.execute("SELECT substr(s.slot_key, 1, 10) AS d FROM parties p JOIN slots s ON s.id = p.slot_id "
                              "WHERE p.id = ?", (pa,)).fetchone()["d"]
    rows = run_async(collect(ctx, run, day))
    row = next(r for r in rows if r["party"]["id"] == pa)
    text = detail_text(run, row)
    assert "📍 Furthest reached (players)" in text and "#4×2, #7×1" in text and "⚠ answers differ, not trusted" in text


def test_prog_check_marks_old_fflogs_data_as_stale_and_shows_an_outage(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    now = clock["now"]
    fight = ctx.db.fight(run["fight_id"])
    ctx.db.upsert_player(2, "Player 2", prog_index=1, fight_id=1, now=NOW)
    add_reached(ctx, fight, 2, confirmed=3)
    ctx.db.conn.execute("UPDATE prog_scores SET updated_utc = ?, latest_utc = ?",
                        ((now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),) * 2)
    old = "\n".join(report_lines(ctx, 2, fight, 100))
    assert "⚠ stale, last checked" in old and "FFLogs data is stale, so the selection is unverified" in old
    assert "✅ Selected is within" not in old
    ctx.db.conn.execute("UPDATE prog_scores SET updated_utc = ?, latest_utc = ?",
                        ((now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),) * 2)
    fresh = "\n".join(report_lines(ctx, 2, fight, 100))
    assert "stale" not in fresh and "✅ Selected is within" in fresh
    answer(ctx, 2, pa, 5)
    ctx.db.conn.execute("UPDATE parties SET ended_utc = ? WHERE id = ?", (now.strftime("%Y-%m-%dT%H:%M:%S+00:00"), pa))
    ctx.db.record_service("fflogs", False, now, "I could not reach FFLogs right now (TimeoutError).")
    text = "\n".join(report_lines(ctx, 2, fight, 100))
    assert "FFLogs has not been answering since" in text and "TimeoutError" in text
    assert "Their latest party: players reported furthest" in text and "one answer, unchecked" in text


class Down:
    """A FFLogs client that fails, then works. Records like the real one via monitor."""
    def __init__(self, ctx):
        self.ctx, self.fail, self.calls = ctx, True, 0

    async def query(self, q, v):
        self.calls += 1
        if self.fail:
            self.ctx.db.record_service("fflogs", False, self.ctx.now(), "I could not reach FFLogs right now (TimeoutError).")
            raise FFLogsError("down")
        self.ctx.db.record_service("fflogs", True, self.ctx.now())
        return {}


class Chan:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kw):
        self.sent.append(text)


def test_organizers_are_told_once_when_fflogs_is_down_and_once_when_it_is_back(ctx, make_run, clock):
    run, pa, _ = two_parties(ctx, make_run)
    ctx.cfg["reminder_channel_id"] = 555
    chan = Chan()

    async def get_channel(cid):
        return chan if cid == 555 else None
    ctx.fflogs = Down(ctx)
    now = NOW
    run_async(reminders.watch_fflogs(ctx, get_channel))                            # nothing recorded yet: silent
    assert chan.sent == [] and ctx.fflogs.calls == 0
    ctx.db.record_service("fflogs", False, now, "boom")
    clock["now"] = now + timedelta(minutes=30)
    run_async(reminders.watch_fflogs(ctx, get_channel))                            # probes (30 >= 10 min), too early to alert
    assert ctx.fflogs.calls == 1 and chan.sent == []
    clock["now"] = now + timedelta(minutes=70)
    run_async(reminders.watch_fflogs(ctx, get_channel))
    assert len(chan.sent) == 1 and "FFLogs has not been answering" in chan.sent[0] and "unchecked" in chan.sent[0]
    clock["now"] = now + timedelta(minutes=100)
    run_async(reminders.watch_fflogs(ctx, get_channel))                            # still down: no second notice
    assert len(chan.sent) == 1
    ctx.fflogs.fail = False
    clock["now"] = now + timedelta(minutes=120)
    run_async(reminders.watch_fflogs(ctx, get_channel))                            # the probe succeeds: tells them it is back
    assert len(chan.sent) == 2 and "answering again" in chan.sent[1]
    run_async(reminders.watch_fflogs(ctx, get_channel))
    assert len(chan.sent) == 2 and ctx.db.service_status("fflogs")["alerted_utc"] is None


def test_a_short_outage_never_alerts_and_the_real_client_reports_to_its_monitor(ctx):
    from bot.fflogs import FFLogsClient
    seen = []
    client = FFLogsClient("id", "secret")
    client.monitor = lambda ok, err: seen.append((ok, err))

    async def fail(q, v):
        raise FFLogsError("nope")

    async def work(q, v):
        return {"x": 1}
    client._query_once = fail
    with pytest.raises(FFLogsError):
        run_async(client.query("{}", {}))
    client._query_once = work
    assert run_async(client.query("{}", {})) == {"x": 1}
    assert seen == [(False, "nope"), (True, None)]
    ctx.db.record_service("fflogs", False, NOW, "x")
    assert ctx.db.record_service("fflogs", True, NOW + timedelta(minutes=1)) is True   # that call ended an outage
