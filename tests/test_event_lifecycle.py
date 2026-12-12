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


# ---------------------------------------------------------------- cancel and undo

from bot import handlers, run_edit                                            # noqa: E402
from bot.solver_io import import_draft                                         # noqa: E402
from conftest import S2, S3, add_party_players, at, confirm, draft_for_day, organizer, run_async   # noqa: E402
from test_retries import G, Server, forbidden                                  # noqa: E402,F401

NOTICE = ("This event was cancelled. You can still play this party if you want to, and you can still press Help if "
          "something comes up, but an organizer might not be around to help.")


def party_on(ctx, run, day, slot, first_id, thread=None):
    ids = add_party_players(ctx, run, [slot], first_id=first_id)
    import_draft(ctx.db, run, draft_for_day(ctx, run, day, slot, ids), ctx.cfg, day)
    confirm(ctx, run, day)
    party = [p for p in ctx.db.parties(run["id"]) if p["slot_key"] == slot][0]
    if thread:
        ctx.db.set_party_thread(party["id"], thread)
    return party


def threads(ctx, *ids):
    s = Server(*ids)
    ctx.get_channel = s.get
    return s


def test_cancel_keeps_played_days_and_cancels_the_rest(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-02T12:00")                                   # 11-01 played, 11-02 and 11-03 not yet
    ok, text = run_edit.cancel_event(ctx, run, actor_id=7)
    assert ok and "cancelled" in text
    rows = {r["day"]: r for r in ctx.db.run_days(run["id"])}
    assert rows["2026-11-01"]["cancelled_utc"] is None
    assert rows["2026-11-02"]["cancelled_utc"] and rows["2026-11-03"]["cancelled_utc"]
    r = ctx.db.run(run["id"])
    assert r["status"] == "closed" and r["cancelled_by"] == "7"
    assert r["cancel_undo_until_utc"] == "2026-11-02T12:15:00+00:00"
    assert ctx.db.run_log(run["id"])[0]["action"] == "cancel"


def test_cancel_refused_when_every_day_started(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-03T23:00")
    ok, text = run_edit.cancel_event(ctx, run, actor_id=7)
    assert not ok and "finishes by itself" in text and ctx.db.run(run["id"])["cancelled_utc"] is None


def test_undo_window_ends_at_the_first_cancelled_party_start(ctx, make_run, clock):
    run = make_run("Event A", earliest="17:00")                     # each day's first slot is 17:00
    party_on(ctx, run, "2026-11-02", S2, 1)
    start = ctx.db.parties(run["id"])[0]["start_utc"]
    at(clock, "2026-11-02T21:50")                                   # the party starts 10 minutes from now
    run_edit.cancel_event(ctx, run, actor_id=7)
    assert ctx.db.run(run["id"])["cancel_undo_until_utc"] == start


def test_undo_cancel_restores_the_event(ctx, make_run, clock):
    run = make_run("Event A", per_day=True)
    at(clock, "2026-10-31T12:00")                                   # nothing played, every cutoff still ahead
    run_edit.cancel_event(ctx, run, actor_id=7)
    ok, text = run_edit.undo_cancel(ctx, ctx.db.run(run["id"]), actor_id=7)
    assert ok
    r = ctx.db.run(run["id"])
    assert r["cancelled_utc"] is None and r["status"] == "open"
    assert all(d["cutoff_utc"] == d["planned_cutoff_utc"] and not d["cancelled_utc"] for d in ctx.db.run_days(run["id"]))
    assert [e["action"] for e in ctx.db.run_log(run["id"])][:2] == ["undo_cancel", "cancel"]


def test_undo_refused_once_the_window_is_over(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    at(clock, "2026-11-02T12:15")
    ok, text = run_edit.undo_cancel(ctx, ctx.db.run(run["id"]), actor_id=7)
    assert not ok and ctx.db.run(run["id"])["cancelled_utc"]


def test_cancel_notice_after_the_window_only_to_parties_not_ended(ctx, make_run, clock):
    run = make_run("Event A")
    party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    done = party_on(ctx, run, "2026-11-03", S3, 20, thread=902)
    ctx.db.conn.execute("UPDATE parties SET status = 'done' WHERE id = ?", (done["id"],))
    s = threads(ctx, 901, 902)
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    assert run_async(run_edit.send_cancel_notices(ctx)) == 0       # still undoable
    at(clock, "2026-11-02T12:15")
    assert run_async(run_edit.send_cancel_notices(ctx)) == 1
    assert s.chans[901].sent == [NOTICE] and s.chans[902].sent == []
    assert run_async(run_edit.send_cancel_notices(ctx)) == 0       # once


def test_cancel_notice_never_sent_after_undo(ctx, make_run, clock):
    run = make_run("Event A")
    party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    s = threads(ctx, 901)
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    run_edit.undo_cancel(ctx, ctx.db.run(run["id"]), actor_id=7)
    at(clock, "2026-11-02T13:00")
    run_async(run_edit.send_cancel_notices(ctx))
    assert s.chans[901].sent == []


def test_cancel_notice_retried_when_refused(ctx, make_run, clock):
    run = make_run("Event A")
    party = party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    s = threads(ctx, 901)
    s.chans[901].blocked = True
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    at(clock, "2026-11-02T12:15")
    run_async(run_edit.send_cancel_notices(ctx))
    assert [(r["kind"], r["key"]) for r in ctx.db.retries_of(G)] == [("cancel_notice", str(party["id"]))]
    s.chans[901].blocked = False
    from bot import retries
    assert run_async(retries.RUNNERS["cancel_notice"](ctx, {"party_id": party["id"]})) is True
    assert s.chans[901].sent == [NOTICE]


def test_cancelled_day_refused_by_export_and_approve(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    it = organizer()
    run_async(handlers.draft_export(ctx, it, day="2026-11-03"))
    assert "was cancelled" in it.text
    it = organizer()
    run_async(handlers.draft_approve(ctx, it, day="2026-11-03"))
    assert "was cancelled" in it.text


def test_no_confirmation_reminders_on_cancelled_days(ctx, make_run, clock):
    from bot.confirmations import send_confirmation_reminders
    run = make_run("Event A")
    party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    s = threads(ctx, 901)
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    at(clock, "2026-11-02T20:30")                                   # inside the reminder window before 22:00
    assert run_async(send_confirmation_reminders(ctx)) == 0 and s.chans[901].sent == []


def test_run_status_shows_recent_changes(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    it = organizer()
    run_async(handlers.run_status(ctx, it, "Event A"))
    everything = it.text + " ".join(m["content"] for m in it.followup.sent)
    assert "Recent changes" in everything and "<@7> cancelled the event" in everything


# ---------------------------------------------------------------- final review fixes

def test_a_failing_thread_does_not_resend_the_other_notices(ctx, make_run, clock):
    import discord
    from types import SimpleNamespace
    run = make_run("Event A")
    party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    party_on(ctx, run, "2026-11-03", S3, 20, thread=902)
    s = threads(ctx, 901, 902)

    async def broken(content=None, **kw):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
    s.chans[902].send = broken
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    at(clock, "2026-11-02T12:15")
    run_async(run_edit.send_cancel_notices(ctx))
    run_async(run_edit.send_cancel_notices(ctx))
    assert s.chans[901].sent == [NOTICE]                              # once, not every minute


def test_a_cancelled_event_stays_in_myschedule_while_the_player_has_a_party(ctx, make_run, clock):
    from bot.services import schedule_runs
    run = make_run("Event A")
    party_on(ctx, run, "2026-11-02", S2, 1, thread=901)
    other = make_run("Event B", start=date(2026, 11, 1), end=date(2026, 11, 3))
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    assert [r["id"] for r in schedule_runs(ctx, 100, uid=1)] == [run["id"], other["id"]]
    assert [r["id"] for r in schedule_runs(ctx, 100, uid=99)] == [other["id"]]


def test_an_event_long_over_closes_quietly(ctx, make_run, clock):
    from test_retries import REMIND, server
    s = server(ctx)
    run = make_run("Old", guild_id=100)
    at(clock, "2026-12-01T12:00")                                     # its last slot ended weeks ago
    assert run_async(run_edit.close_finished(ctx)) == [run["id"]]
    assert s.chans[REMIND].sent == []


def test_opening_and_editing_details_are_logged(ctx, make_run):
    run = make_run("Event A", status="draft")
    run_async(run_edit.open_event(ctx, run, actor_id=7))
    run_edit.edit_details(ctx, ctx.db.run(run["id"]), "Event B", None, actor_id=7)
    assert [e["action"] for e in ctx.db.run_log(run["id"])] == ["edit_details", "open"]


def test_days_cannot_change_once_the_event_is_over(ctx, make_run, clock):
    run = make_run("Event A")
    at(clock, "2026-11-02T12:00")
    run_edit.cancel_event(ctx, run, actor_id=7)
    ok, text = run_edit.change_days(ctx, ctx.db.run(run["id"]), "2026-11-09", [], actor_id=7)
    assert not ok and "over" in text
