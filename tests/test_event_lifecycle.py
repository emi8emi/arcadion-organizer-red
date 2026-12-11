"""Event lifecycle: planned cutoffs, cancel fields, the action log (migration 0028), phases, cancel and undo."""
from datetime import date, datetime, timedelta, timezone

from conftest import NOW

UTC = timezone.utc


def days(ctx, run):
    return {r["day"]: r for r in ctx.db.run_days(run["id"])}


# ---------------------------------------------------------------- storage

def test_planned_cutoff_is_set_on_create_and_kept_when_closing(ctx, make_run):
    run = make_run("Event A")
    for r in ctx.db.run_days(run["id"]):
        assert r["planned_cutoff_utc"] == r["cutoff_utc"]
    day = ctx.db.run_days(run["id"])[0]["day"]
    planned = days(ctx, run)[day]["planned_cutoff_utc"]
    ctx.db.set_cutoff(run["id"], day, NOW)
    assert days(ctx, run)[day]["planned_cutoff_utc"] == planned
    later = NOW + timedelta(days=2)
    ctx.db.set_cutoff(run["id"], day, later, planned=True)
    row = days(ctx, run)[day]
    assert row["cutoff_utc"] == row["planned_cutoff_utc"] != planned


def test_added_days_get_a_planned_cutoff(ctx, make_run):
    from bot.grid import run_slots
    run = make_run("Event A")
    slots = run_slots(date(2026, 11, 9), date(2026, 11, 9), ctx.grid, None, None)
    cut = datetime(2026, 11, 8, 4, 59, tzinfo=UTC)
    ctx.db.add_days(run["id"], slots, {"2026-11-09": cut})
    row = days(ctx, run)["2026-11-09"]
    assert row["planned_cutoff_utc"] == row["cutoff_utc"]


def test_cancel_fields_set_and_clear(ctx, make_run):
    run = make_run("Event A")
    day = ctx.db.run_days(run["id"])[-1]["day"]
    ctx.db.set_run_cancel(run["id"], NOW, "7", NOW + timedelta(minutes=15))
    ctx.db.set_day_cancelled(run["id"], day, NOW)
    r = ctx.db.run(run["id"])
    assert r["cancelled_utc"] and r["cancelled_by"] == "7" and r["cancel_undo_until_utc"]
    assert days(ctx, run)[day]["cancelled_utc"]
    ctx.db.clear_run_cancel(run["id"])
    r = ctx.db.run(run["id"])
    assert (r["cancelled_utc"], r["cancelled_by"], r["cancel_undo_until_utc"], r["cancel_notice_utc"]) == (None,) * 4
    assert all(d["cancelled_utc"] is None for d in ctx.db.run_days(run["id"]))


def test_cancel_notices_due_only_after_the_window_and_once(ctx, make_run):
    run = make_run("Event A")
    until = NOW + timedelta(minutes=15)
    ctx.db.set_run_cancel(run["id"], NOW, "7", until)
    assert ctx.db.cancel_notices_due(NOW) == []
    assert [r["id"] for r in ctx.db.cancel_notices_due(until)] == [run["id"]]
    ctx.db.set_cancel_notice(run["id"], until)
    assert ctx.db.cancel_notices_due(until + timedelta(minutes=1)) == []


def test_run_log_newest_first_and_limited(ctx, make_run):
    run = make_run("Event A")
    for i in range(7):
        ctx.db.log_run(run["id"], None if i == 6 else "7", f"a{i}", NOW + timedelta(minutes=i), detail={"i": i})
    rows = ctx.db.run_log(run["id"])
    assert [r["action"] for r in rows] == ["a6", "a5", "a4", "a3", "a2"]
    assert rows[0]["actor_id"] is None and rows[1]["actor_id"] == "7"


def test_card_hash_and_tz_asked_are_stored(ctx, make_run):
    run = make_run("Event A")
    ctx.db.set_card_hash(run["id"], "abc")
    assert ctx.db.run(run["id"])["card_hash"] == "abc"
    ctx.db.upsert_player(5, "P5", now=NOW)
    ctx.db.mark_tz_asked(5, NOW)
    assert ctx.db.get_player("5")["tz_asked_utc"]


# ---------------------------------------------------------------- phases

def test_phase_moves_from_open_to_closed_to_finished(ctx, make_run, clock):
    from bot.services import event_phase, run_last_slot_end
    run = make_run("Event A")
    assert event_phase(ctx, run) == "open"
    ctx.db.set_run_status(run["id"], "closed")
    run = ctx.db.run(run["id"])
    assert event_phase(ctx, run) == "closed"
    clock["now"] = run_last_slot_end(ctx, run)
    assert event_phase(ctx, run) == "finished"
    assert event_phase(ctx, make_run("Draft", status="draft")) == "draft"


def test_a_cancelled_event_is_cancelled_whatever_its_slots(ctx, make_run, clock):
    from bot.services import cancel_undoable, event_phase
    run = make_run("Event A")
    ctx.db.set_run_cancel(run["id"], NOW, "7", NOW + timedelta(minutes=15))
    run = ctx.db.run(run["id"])
    assert event_phase(ctx, run) == "cancelled" and cancel_undoable(ctx, run)
    clock["now"] = NOW + timedelta(minutes=15)
    assert not cancel_undoable(ctx, run)
    clock["now"] = datetime(2026, 12, 1, tzinfo=UTC)
    assert event_phase(ctx, run) == "cancelled"


def test_organizer_pickers_hide_finished_and_expired_cancels(ctx, make_run, clock):
    from bot.services import organizer_runs
    draft = make_run("Draft", status="draft")
    open_ = make_run("Open")
    closed = make_run("Closed", status="closed")
    finished = make_run("Finished", start=date(2026, 10, 20), end=date(2026, 10, 21), status="closed",
                        deadline=datetime(2026, 10, 18, tzinfo=UTC))
    cancelled = make_run("Cancelled")
    ctx.db.set_run_cancel(cancelled["id"], NOW, "7", NOW + timedelta(minutes=15))
    ids = lambda: [r["id"] for r in organizer_runs(ctx, 100)]           # noqa: E731
    assert ids() == [draft["id"], open_["id"], closed["id"], cancelled["id"]]
    assert finished["id"] not in ids()
    clock["now"] = NOW + timedelta(minutes=15)
    assert ids() == [draft["id"], open_["id"], closed["id"]]


def test_myschedule_keeps_a_closed_event_until_it_finishes(ctx, make_run, clock):
    from bot.services import run_last_slot_end, schedule_runs
    run = make_run("Event A", status="closed")
    assert [r["id"] for r in schedule_runs(ctx, 100)] == [run["id"]]
    other = make_run("Old", start=date(2026, 10, 20), end=date(2026, 10, 21), status="closed",
                     deadline=datetime(2026, 10, 18, tzinfo=UTC))
    assert [r["id"] for r in schedule_runs(ctx, 100)] == [run["id"]]     # the finished one is left out
    clock["now"] = run_last_slot_end(ctx, run)
    assert [r["id"] for r in schedule_runs(ctx, 100)] == [other["id"]]   # nothing current: the newest run
