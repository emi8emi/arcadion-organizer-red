"""The real start and end of a party: 🎮 We started and 🏁 We actually finished (migration 0022)."""
from datetime import datetime, timedelta, timezone

from bot import parties, party_views
from bot.db import iso
from bot.prog_queue import party_window
from bot.votes import party_end
from conftest import organizer, player, run_async
from test_party_actions import approved, end_it

START = datetime(2026, 11, 2, 22, 0, tzinfo=timezone.utc)      # S2: Mon 2 Nov 17:00 Eastern, 90 minutes


def start(ctx, pid, who=1):
    it = organizer(user_id=who) if who == 500 else player(who)
    run_async(party_views.press_start(ctx, it, pid))
    return it


def finish(ctx, pid, who=1):
    it = player(who)
    run_async(party_views.press_finish(ctx, it, pid))
    return it


def buttons(thread):
    view = [e for e in thread.edits if e.get("view") is not None][-1]["view"]
    return [c.item.custom_id for c in view.children]


def test_we_started_moves_the_automatic_end_past_the_slot(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=20)
    it = start(ctx, pid)
    assert "automatically" in it.text
    p = ctx.db.party(pid)
    assert p["started_utc"] == iso(START + timedelta(minutes=20))
    assert party_end(p) == START + timedelta(minutes=110)
    assert f"pstart:{pid}" not in buttons(thread)
    assert any("started" in (m.get("content") or "") for m in thread.sent)
    clock["now"] = START + timedelta(minutes=95)                         # past the slot's end, still playing
    assert run_async(parties.auto_end_parties(ctx)) == []
    clock["now"] = START + timedelta(minutes=110)
    assert run_async(parties.auto_end_parties(ctx)) == [pid]
    p = ctx.db.party(pid)
    assert p["ended_utc"] == iso(START + timedelta(minutes=110))
    assert p["scheduled_end_utc"] == iso(START + timedelta(minutes=90))    # when it would have ended naturally
    assert f"pfinish:{pid}" in buttons(thread)
    assert "We actually finished" in thread.sent[-1]["content"]           # told in the thread, not just a button


def test_we_started_is_for_members_and_organizers_once_and_in_its_window(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START - timedelta(minutes=31)
    assert "30 minutes" in start(ctx, pid).text and not ctx.db.party(pid)["started_utc"]
    clock["now"] = START - timedelta(minutes=10)
    assert "only" in start(ctx, pid, who=99).text.lower() and not ctx.db.party(pid)["started_utc"]
    start(ctx, pid, who=500)                                               # an organizer may press it
    assert ctx.db.party(pid)["started_utc"] == iso(START - timedelta(minutes=10))
    assert "already" in start(ctx, pid, who=2).text
    assert ctx.db.party(pid)["started_utc"] == iso(START - timedelta(minutes=10))


def test_we_started_is_refused_once_the_slot_is_over(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=91)
    assert "over" in start(ctx, pid).text and not ctx.db.party(pid)["started_utc"]


def test_we_actually_finished_records_the_real_end_once(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=20)
    start(ctx, pid)
    clock["now"] = START + timedelta(minutes=110)
    run_async(parties.auto_end_parties(ctx))
    clock["now"] = START + timedelta(minutes=150)
    finish(ctx, pid, who=2)
    p = ctx.db.party(pid)
    assert p["finished_utc"] == iso(START + timedelta(minutes=150))
    minutes = {r["minutes"] for r in ctx.db.conn.execute("SELECT minutes FROM play_log WHERE slot_id = ?",
                                                          (p["slot_id"],))}
    assert minutes == {130}                                                 # real start to real end
    assert f"pfinish:{pid}" not in buttons(thread)
    assert "already" in finish(ctx, pid).text
    assert party_window(ctx, p) == (START - timedelta(minutes=30), START + timedelta(minutes=180))   # slot start: 🎮 was late


def test_we_actually_finished_needs_an_automatic_end_within_the_hour(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=30)
    assert "automatically" in finish(ctx, pid).text and not ctx.db.party(pid)["finished_utc"]
    clock["now"] = START + timedelta(minutes=90)
    run_async(parties.auto_end_parties(ctx))
    clock["now"] = START + timedelta(minutes=151)                           # 61 minutes after the automatic end
    assert "hour" in finish(ctx, pid).text and not ctx.db.party(pid)["finished_utc"]
    assert "only" in finish(ctx, pid, who=99).text.lower()


def test_an_early_end_with_the_button_has_no_finish_button(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=60)
    end_it(ctx, pid, 1)
    assert f"pfinish:{pid}" not in buttons(thread)
    assert "automatically" in finish(ctx, pid).text


def test_undo_after_a_real_end_forgets_it(ctx, make_run, clock):
    from test_party_actions import Thread  # noqa: F401
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=90)
    run_async(parties.auto_end_parties(ctx))
    clock["now"] = START + timedelta(minutes=100)
    finish(ctx, pid)
    assert ctx.db.undo_end_party(pid, clock["now"], 500)
    p = ctx.db.party(pid)
    assert p["finished_utc"] is None and p["scheduled_end_utc"] is None and p["ended_utc"] is None


def test_after_downtime_no_finish_is_offered_past_the_hour(ctx, make_run, clock):
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=90 + 61)                     # the bot was down at the end
    sent = len(thread.sent)
    assert run_async(parties.auto_end_parties(ctx)) == [pid]
    assert len(thread.sent) == sent                                       # no "press within an hour" message
    assert f"pfinish:{pid}" not in buttons(thread)


def test_an_old_slot_thread_waits_for_a_late_start(ctx, make_run, clock):
    from bot.threads_cleanup import cleanup_threads
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=30)
    start(ctx, pid)
    clock["now"] = START + timedelta(minutes=120)
    run_async(parties.auto_end_parties(ctx))                              # ended at +120, not the slot's +90
    p = ctx.db.party(pid)
    legacy = run_async(chan.create_thread("old slot thread"))
    ctx.db.set_slot_thread(p["slot_id"], legacy.id)
    ctx.db.conn.execute("UPDATE parties SET thread_id = NULL")
    ctx.db.conn.commit()
    clock["now"] = START + timedelta(days=2, minutes=100)                 # 2 days after the slot end, not the party's
    assert run_async(cleanup_threads(ctx)) == 0
    clock["now"] = START + timedelta(days=2, minutes=121)
    assert run_async(cleanup_threads(ctx)) == 1


def test_an_automatic_end_cannot_be_undone_since_it_would_end_again(ctx, make_run, clock):
    from test_party_actions import press
    run, pid, thread, chan = approved(ctx, make_run)
    clock["now"] = START + timedelta(minutes=95)
    run_async(parties.auto_end_parties(ctx))
    org = press(ctx, pid, organizer(user_id=500))
    assert "Undo it?" not in org.text and "🏁 We actually finished" in org.text
    assert not org.response.sent[0].get("view")


def test_a_run_deleted_during_auto_end_does_not_stop_the_loop(ctx, make_run, clock, monkeypatch):
    from bot import prog_queue
    run, pid, thread, chan = approved(ctx, make_run)
    monkeypatch.setattr(prog_queue, "enqueue_party_end", lambda ctx_, party_id: ctx.db.delete_run(run["id"]))
    clock["now"] = START + timedelta(minutes=90)
    assert run_async(parties.auto_end_parties(ctx)) == [pid]                # an organizer deleted it meanwhile
