"""/run edit: one panel to open, close and adjust an event."""
import discord
from datetime import date, datetime, timezone
import pytest

from bot import handlers, run_edit
from bot.commands import RunGroup
from conftest import SLOT, add_player, organizer, player, run_async

UTC = timezone.utc


def panel(ctx, name=None):
    it = organizer()
    run_async(run_edit.start(ctx, it, name))
    sent = it.response.sent[0]
    return it, sent["view"], sent["content"]


def click(it, button, **kw):
    it2 = organizer()
    run_async(button.callback(it2))
    return it2


def text_of(it):
    return it.response.edits[-1]["content"] if it.response.edits else it.text


def test_the_commands_are_edit_only(ctx):
    names = {c.name for c in RunGroup(ctx).commands}
    assert {"create", "edit", "spec", "status"} <= names and not names & {"open", "close", "extend"}


def test_the_panel_shows_the_event_and_its_days(ctx, make_run):
    run = make_run("Event A", status="draft")
    _, view, content = panel(ctx)
    assert "**Event A** · not open yet" in content and content.count("•") + content.count("▶") == len(ctx.db.run_days(run["id"]))
    assert view.toggle.label == "Open event" and view.close_day_button.disabled


def test_open_and_close_event_from_the_panel(ctx, make_run):
    run = make_run("Event A", status="draft")
    _, view, _ = panel(ctx)
    it = click(None, view.toggle)
    assert ctx.db.run(run["id"])["status"] == "open" and "is open" in text_of(it)
    assert view.toggle.label == "Close event" and not view.close_day_button.disabled
    add_player(ctx, run, 1, ["melee"], 0, [SLOT])
    it = yes(click(None, view.toggle))
    assert ctx.db.run(run["id"])["status"] == "closed" and "closed for every day, with 1 players" in text_of(it)
    assert view.toggle.label == "Reopen event" and view.close_day_button.disabled


def test_close_one_day_now(ctx, make_run):
    run = make_run("Event A")
    _, view, _ = panel(ctx)
    day = view.day
    it = yes(click(None, view.close_day_button))
    assert "closed now" in text_of(it) and ctx.db.run(run["id"])["status"] == "open"
    assert ctx.db.run_day(run["id"], day)["snapshot_utc"] is not None
    assert view.close_day_button.disabled or view.day != day      # that day is done


def test_change_a_cutoff_and_reject_a_bad_one(ctx, make_run):
    run = make_run("Event A")
    _, view, _ = panel(ctx)
    day = view.day
    modal = run_edit.CutoffModal(view)
    modal.cutoff._value, modal.tz._value = "2026-10-26 18:00", ""
    it = organizer()
    run_async(modal.on_submit(it))
    assert "now close" in text_of(it)
    assert ctx.db.run_day(run["id"], day)["cutoff_utc"].startswith("2026-10-26T22:00")      # 18:00 EDT
    before = ctx.db.run_day(run["id"], day)["cutoff_utc"]
    modal = run_edit.CutoffModal(view)
    modal.cutoff._value = "soon"
    it = organizer()
    run_async(modal.on_submit(it))
    assert "as YYYY-MM-DD HH:MM" in text_of(it) and ctx.db.run_day(run["id"], day)["cutoff_utc"] == before


def test_moving_a_cutoff_reopens_a_closed_event(ctx, make_run):
    run = make_run("Event A")
    _, view, _ = panel(ctx)
    yes(click(None, view.toggle))                                 # close the event
    assert ctx.db.run(run["id"])["status"] == "closed"
    modal = run_edit.CutoffModal(view)
    modal.cutoff._value = "2026-10-27 18:00"
    run_async(modal.on_submit(organizer()))
    assert ctx.db.run(run["id"])["status"] == "open" and not view.toggle.disabled


def test_rename_and_group_size(ctx, make_run):
    a = make_run("Event A")
    make_run("Event B", start=date(2026, 11, 1), end=date(2026, 11, 3))
    _, view, _ = panel(ctx, "Event A")
    modal = run_edit.DetailsModal(view)
    assert modal.size is None                                       # roles event: no group size
    modal.name._value = "event b"
    it = organizer()
    run_async(modal.on_submit(it))
    assert "already an event called" in text_of(it) and ctx.db.run(a["id"])["name"] == "Event A"
    modal = run_edit.DetailsModal(view)
    modal.name._value = "Renamed"
    run_async(modal.on_submit(organizer()))
    assert ctx.db.run(a["id"])["name"] == "Renamed" and "**Renamed**" in view.text()


def test_an_availability_event_can_change_its_group_size(ctx):
    from test_availability_events import make
    run = make(ctx, party_size=4)
    _, view, _ = panel(ctx)
    modal = run_edit.DetailsModal(view)
    assert modal.size is not None
    modal.name._value, modal.size._value = "Game night 2", "6"
    run_async(modal.on_submit(organizer()))
    run = ctx.db.run(run["id"])
    assert run["name"] == "Game night 2" and run["party_size"] == 6
    assert run["spec"]["name"] == "Game night 2" and run["spec"]["party_size"] == 6
    modal = run_edit.DetailsModal(view)
    modal.name._value, modal.size._value = "Game night 2", "0"
    it = organizer()
    run_async(modal.on_submit(it))
    assert "whole number from 1 to 100" in text_of(it) and ctx.db.run(run["id"])["party_size"] == 6


def test_several_live_events_show_a_picker_first(ctx, make_run):
    a = make_run("Event A")
    b = make_run("Event B", start=date(2026, 11, 1), end=date(2026, 11, 3))
    it = organizer()
    run_async(run_edit.start(ctx, it))
    picker = it.response.sent[0]["view"]
    assert [o.label for o in picker.select.options] == ["Event A", "Event B"]
    picker.select._values = [str(b["id"])]
    chosen = organizer()
    run_async(picker.select.callback(chosen))
    assert "**Event B**" in chosen.response.edits[-1]["content"]


def test_only_organizers_and_only_the_panels_owner(ctx, make_run):
    make_run("Event A")
    it = player(5)
    run_async(run_edit.start(ctx, it))
    assert "Only organizers" in it.text
    _, view, _ = panel(ctx)
    stranger = organizer(user_id=999)
    assert run_async(view.interaction_check(stranger)) is False
    assert run_async(view.interaction_check(organizer())) is True


def test_an_unknown_name_is_reported(ctx, make_run):
    make_run("Event A")
    it = organizer()
    run_async(run_edit.start(ctx, it, "nope"))
    assert "No run called 'nope'" in it.text


# ---------------------------------------------------------------- change days and delete

def days_of(ctx, run):
    return [r["day"] for r in ctx.db.run_days(run["id"])]


def submit_days(view, add="", remove=()):
    modal = run_edit.DaysModal(view)
    modal.add._value = add
    modal.remove[0]._values = list(remove)
    it = organizer()
    run_async(modal.on_submit(it))
    return text_of(it)


def test_add_days_copy_the_first_days_window_and_get_the_default_cutoff(ctx, make_run):
    run = make_run("Event A")
    before = days_of(ctx, run)
    _, view, _ = panel(ctx)
    text = submit_days(view, "2026-11-20 to 2026-11-21, 2026-11-25")
    assert "added 3 day(s)" in text
    assert days_of(ctx, run) == before + ["2026-11-20", "2026-11-21", "2026-11-25"]
    keys = [s["slot_key"] for s in ctx.db.run_slots(run["id"]) if s["slot_key"].startswith("2026-11-20")]
    assert keys and keys[0] == "2026-11-20T08:00"
    assert ctx.db.run(run["id"])["end_date"] == "2026-11-25"
    assert ctx.db.run_day(run["id"], "2026-11-20")["cutoff_utc"].startswith("2026-11-20T04:59")     # 23:59 the day before
    assert "2026-11-25" in {o.value for o in view.day_select.options}


def test_adding_a_day_that_exists_or_garbage_changes_nothing(ctx, make_run):
    run = make_run("Event A")
    before = days_of(ctx, run)
    _, view, _ = panel(ctx)
    assert "Nothing to change" in submit_days(view, before[0])
    assert "Add days:" in submit_days(view, "whenever")
    assert days_of(ctx, run) == before


def test_remove_a_day_drops_its_signups_and_keeps_the_others(ctx, make_run):
    run = make_run("Event A")
    days = days_of(ctx, run)
    add_player(ctx, run, 1, ["melee"], 0, [SLOT])
    gone = SLOT[:10]
    _, view, _ = panel(ctx)
    text = submit_days(view, "", [gone])
    assert "removed 1 day(s)" in text and "dropped 1 signed-up slot(s)" in text
    assert days_of(ctx, run) == [d for d in days if d != gone]
    assert ctx.db.ticked_keys(run["id"], 1) == []
    assert not [s for s in ctx.db.run_slots(run["id"]) if s["slot_key"].startswith(gone)]
    if view.day == gone:
        raise AssertionError("the panel still points at a removed day")


def test_a_day_with_parties_or_an_export_cannot_be_removed(ctx, make_run):
    from test_approve import setup_day, D2
    run, _ = setup_day(ctx, make_run)
    _, view, _ = panel(ctx)
    day = ctx.db.parties(run["id"])[0]["slot_key"][:10]
    before = days_of(ctx, run)
    assert "cannot be removed: it has parties" in submit_days(view, "", [day])
    assert days_of(ctx, run) == before
    ctx.db.mark_exported(run["id"], before[0], ctx.now())
    assert "it was exported" in submit_days(view, "", [before[0]])


def test_the_last_day_cannot_be_removed_and_the_limit_holds(ctx, make_run):
    run = make_run("Event A")
    _, view, _ = panel(ctx)
    assert "at least one day" in submit_days(view, "", days_of(ctx, run))
    ctx.cfg["max_run_days"] = len(days_of(ctx, run))
    assert "at most" in submit_days(view, "2026-12-01")


def test_the_stored_spec_follows_the_days(ctx):
    from test_availability_events import make
    run = make(ctx)
    _, view, _ = panel(ctx)
    submit_days(view, "2026-11-10", ["2026-11-02"])
    spec = ctx.db.run(run["id"])["spec"]
    assert [d["date"] for d in spec["days"]] == ["2026-11-03", "2026-11-10"]
    assert ctx.db.run(run["id"])["start_date"] == "2026-11-03"


def debug_delete(ctx, name="Event A"):
    it = organizer()
    run_async(run_edit.debug_delete(ctx, it, name))
    return it, it.response.sent[0]["view"]


def test_panel_has_cancel_not_delete(ctx, make_run):
    make_run("Event A")
    _, view, _ = panel(ctx)
    labels = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert "Cancel event" in labels and "Delete event" not in labels


def test_cancel_from_the_panel_asks_first_and_undo_is_on_the_toggle(ctx, make_run, clock):
    run = make_run("Event A")
    clock["now"] = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    _, view, _ = panel(ctx)
    it = click(None, view.cancel_button)
    assert "Cancel **Event A**" in it.response.edits[-1]["content"] and ctx.db.run(run["id"])["cancelled_utc"] is None
    done = yes(it)
    assert "is cancelled" in text_of(done) and view.toggle.label == "Undo cancel" and not view.toggle.disabled
    back = click(None, view.toggle)
    assert "back on" in text_of(back) and ctx.db.run(run["id"])["cancelled_utc"] is None


def test_debug_delete_event_still_deletes(ctx, make_run):
    run = make_run("Event A")
    add_player(ctx, run, 1, ["melee"], 0, [SLOT])
    it, confirm = debug_delete(ctx)
    assert "Delete **Event A** for good" in it.response.sent[0]["content"] and "1 signed-up players" in confirm.text()
    assert ctx.db.run(run["id"]) is not None                     # nothing deleted yet
    done = organizer()
    run_async(confirm.children[0].callback(done))                 # Yes, delete it
    assert ctx.db.run(run["id"]) is None and "was deleted" in done.response.edits[-1]["content"]


def test_debug_delete_only_for_its_owner(ctx, make_run):
    run = make_run("Event A", status="closed")
    _, confirm = debug_delete(ctx)
    assert run_async(confirm.interaction_check(organizer(user_id=999))) is False
    run_async(confirm.children[0].callback(organizer()))
    assert ctx.db.run(run["id"]) is None


def test_a_second_panel_left_open_after_the_event_was_deleted_says_so(ctx, make_run):
    run = make_run("Event A")
    _, first, _ = panel(ctx)
    _, second, _ = panel(ctx)
    ctx.db.delete_run(run["id"])                                  # deleted from the first panel, say
    for view in (first, second):
        it = organizer()
        assert run_async(view.interaction_check(it)) is False
        assert "no longer exists" in it.response.edits[-1]["content"] and it.response.edits[-1]["view"] is None


# ---------------------------------------------------------------- closing an event by itself

def test_an_open_event_closes_by_itself_once_its_last_slot_ended(ctx, make_run, clock):
    run = make_run("Event A")
    add_player(ctx, run, 1, ["melee"], 0, [SLOT])
    clock["now"] = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    assert run_async(run_edit.close_finished(ctx)) == [run["id"]]
    assert ctx.db.run(run["id"])["status"] == "closed"
    assert all(d["snapshot_utc"] for d in ctx.db.run_days(run["id"]))
    assert run_async(run_edit.close_finished(ctx)) == []                   # nothing left to do


def test_an_event_stays_open_while_its_last_day_is_still_being_played(ctx, make_run, clock):
    run = make_run("Event A")                                   # every cutoff passed on 2026-10-30
    clock["now"] = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)     # 2026-11-03's slots are still ahead
    assert run_async(run_edit.close_finished(ctx)) == []
    assert ctx.db.run(run["id"])["status"] == "open"


def test_closing_by_itself_leaves_drafts_and_other_servers_alone(ctx, make_run, clock):
    draft = make_run("Draft", status="draft")
    other = make_run("Elsewhere", guild_id=200)
    clock["now"] = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    assert run_async(run_edit.close_finished(ctx)) == [other["id"]]
    assert ctx.db.run(draft["id"])["status"] == "draft"
    assert ctx.db.run(other["id"])["status"] == "closed"


# ---------------------------------------------------------------- confirm closing, reopen

def yes(it):
    """Press the first button of the confirm step the panel just showed."""
    confirm = it.response.edits[-1]["view"]
    done = organizer()
    run_async(confirm.children[0].callback(done))
    return done


def test_close_event_asks_first(ctx, make_run):
    run = make_run("Event A")
    _, view, _ = panel(ctx)
    it = click(None, view.toggle)
    assert "Close **Event A**" in it.response.edits[-1]["content"]
    assert ctx.db.run(run["id"])["status"] == "open"
    done = yes(it)
    assert ctx.db.run(run["id"])["status"] == "closed" and "is closed for every day" in text_of(done)


def test_close_day_asks_first(ctx, make_run):
    run = make_run("Event A", per_day=True)
    _, view, _ = panel(ctx)
    it = click(None, view.close_day_button)
    assert ctx.db.run_day(run["id"], view.day)["cutoff_utc"] == ctx.db.run_day(run["id"], view.day)["planned_cutoff_utc"]
    yes(it)
    row = ctx.db.run_day(run["id"], view.day)
    assert row["cutoff_utc"] < row["planned_cutoff_utc"]


def _per_day_run_after_day_one(ctx, make_run, clock):
    run = make_run("Event A", per_day=True)
    clock["now"] = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)           # 11-01 is past its cutoff, 11-02/03 are not
    return run


def test_reopen_event_restores_planned_cutoffs(ctx, make_run, clock):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    planned = {r["day"]: r["planned_cutoff_utc"] for r in ctx.db.run_days(run["id"])}
    before = {r["day"]: r["cutoff_utc"] for r in ctx.db.run_days(run["id"])}
    run_edit.close_event(ctx, run, actor_id=1)
    assert all(r["snapshot_utc"] for r in ctx.db.run_days(run["id"]))
    text = run_edit.reopen_event(ctx, ctx.db.run(run["id"]), actor_id=1)
    assert "reopened" in text and ctx.db.run(run["id"])["status"] == "open"
    rows = {r["day"]: r for r in ctx.db.run_days(run["id"])}
    assert rows["2026-11-01"]["cutoff_utc"] == before["2026-11-01"] and rows["2026-11-01"]["snapshot_utc"]
    for d in ("2026-11-02", "2026-11-03"):
        assert rows[d]["cutoff_utc"] == planned[d] and rows[d]["snapshot_utc"] is None


def test_a_close_that_fails_half_way_changes_nothing(ctx, make_run, clock, monkeypatch):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    before = [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])]

    def broken(*a, **kw):
        raise RuntimeError("crash")
    monkeypatch.setattr(ctx.db, "set_run_status", broken)
    with pytest.raises(RuntimeError):
        run_edit.close_event(ctx, run, actor_id=1)
    assert [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])] == before


def test_a_reopen_that_fails_half_way_keeps_the_day_closed_with_its_snapshot(ctx, make_run, clock, monkeypatch):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    run_edit.close_event(ctx, run, actor_id=1)
    before = [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])]

    def broken(*a, **kw):
        raise RuntimeError("crash")
    monkeypatch.setattr(ctx.db, "clear_snapshot", broken)
    with pytest.raises(RuntimeError):
        run_edit.reopen_event(ctx, ctx.db.run(run["id"]), actor_id=1)
    assert [(r["day"], r["cutoff_utc"], r["snapshot_utc"]) for r in ctx.db.run_days(run["id"])] == before


def test_reopen_refused_when_nothing_qualifies(ctx, make_run, clock):
    run = make_run("Event A", status="closed")                            # every cutoff passed on 10-30
    clock["now"] = datetime(2026, 10, 31, tzinfo=UTC)
    text = run_edit.reopen_event(ctx, run, actor_id=1)
    assert text.startswith("No day can reopen") and ctx.db.run(run["id"])["status"] == "closed"


def test_exported_day_stays_closed_on_reopen(ctx, make_run, clock):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    run_edit.close_event(ctx, run, actor_id=1)
    ctx.db.mark_exported(run["id"], "2026-11-02", clock["now"])
    run_edit.reopen_event(ctx, ctx.db.run(run["id"]), actor_id=1)
    rows = {r["day"]: r for r in ctx.db.run_days(run["id"])}
    assert rows["2026-11-02"]["cutoff_utc"] < rows["2026-11-02"]["planned_cutoff_utc"]
    assert rows["2026-11-03"]["cutoff_utc"] == rows["2026-11-03"]["planned_cutoff_utc"]


def test_reopen_day_only_for_a_day_closed_early(ctx, make_run, clock):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    d2 = ctx.db.run_day(run["id"], "2026-11-02")
    assert not run_edit.can_reopen_day(ctx, run, d2)                       # still open
    run_edit.close_day(ctx, run, d2, actor_id=1)
    d2 = ctx.db.run_day(run["id"], "2026-11-02")
    assert run_edit.can_reopen_day(ctx, run, d2)
    assert not run_edit.can_reopen_day(ctx, run, ctx.db.run_day(run["id"], "2026-11-01"))   # closed on time
    text = run_edit.reopen_day(ctx, ctx.db.run(run["id"]), d2, actor_id=1)
    d2 = ctx.db.run_day(run["id"], "2026-11-02")
    assert "reopened" in text and d2["cutoff_utc"] == d2["planned_cutoff_utc"] and d2["snapshot_utc"] is None


def test_reopen_day_reopens_a_closed_event(ctx, make_run, clock):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    run_edit.close_event(ctx, run, actor_id=1)
    run_edit.reopen_day(ctx, ctx.db.run(run["id"]), ctx.db.run_day(run["id"], "2026-11-03"), actor_id=1)
    assert ctx.db.run(run["id"])["status"] == "open"


def test_panel_toggle_reads_reopen_then_finished(ctx, make_run, clock):
    from bot.services import run_last_slot_end
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    run_edit.close_event(ctx, run, actor_id=1)
    _, view, _ = panel(ctx)
    assert view.toggle.label == "Reopen event" and not view.toggle.disabled
    clock["now"] = run_last_slot_end(ctx, run)
    view.sync()
    assert view.toggle.label == "Event finished" and view.toggle.disabled


def test_change_cutoff_sets_the_planned_cutoff_and_is_refused_once_finished(ctx, make_run, clock):
    from bot.services import run_last_slot_end
    run = make_run("Event A", per_day=True)
    row = ctx.db.run_day(run["id"], "2026-11-03")
    run_edit.move_cutoff(ctx, run, row, "2026-11-02 20:00", actor_id=1)
    row = ctx.db.run_day(run["id"], "2026-11-03")
    assert row["cutoff_utc"] == row["planned_cutoff_utc"] == "2026-11-03T01:00:00+00:00"
    ctx.db.set_run_status(run["id"], "closed")
    clock["now"] = run_last_slot_end(ctx, run)
    text = run_edit.move_cutoff(ctx, ctx.db.run(run["id"]), row, "2026-11-02 20:00", actor_id=1)
    assert "over" in text


def test_close_and_reopen_are_logged(ctx, make_run, clock):
    run = _per_day_run_after_day_one(ctx, make_run, clock)
    run_edit.close_event(ctx, run, actor_id=1)
    run_edit.reopen_event(ctx, ctx.db.run(run["id"]), actor_id=1)
    assert [r["action"] for r in ctx.db.run_log(run["id"])] == ["reopen", "close"]
    assert ctx.db.run_log(run["id"])[0]["actor_id"] == "1"


# ---------------------------------------------------------------- auto-close tells the organizers

def _finished_clock(clock):
    clock["now"] = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)     # the morning after the last slot


def test_auto_close_tells_the_reminder_channel(ctx, make_run, clock):
    from test_retries import REMIND, server
    s = server(ctx)
    run = make_run("Event A", guild_id=100)
    _finished_clock(clock)
    run_async(run_edit.close_finished(ctx))
    assert s.chans[REMIND].sent == ["**Event A** closed by itself; its last slot ended."]


def test_auto_close_note_is_retried_when_refused(ctx, make_run, clock):
    from test_retries import G, REMIND, server
    s = server(ctx)
    s.chans[REMIND].blocked = True
    run = make_run("Event A", guild_id=100)
    _finished_clock(clock)
    run_async(run_edit.close_finished(ctx))
    assert ctx.db.run(run["id"])["status"] == "closed"
    assert [(r["kind"], r["key"]) for r in ctx.db.retries_of(G)] == [("organizer_note", f"autoclose:{run['id']}")]


def test_auto_close_without_a_reminder_channel_still_closes(ctx, make_run, clock):
    run = make_run("Event A")
    _finished_clock(clock)
    assert run_async(run_edit.close_finished(ctx)) == [run["id"]]


def test_auto_close_is_logged_as_the_bot(ctx, make_run, clock):
    run = make_run("Event A")
    _finished_clock(clock)
    run_async(run_edit.close_finished(ctx))
    [entry] = ctx.db.run_log(run["id"])
    assert entry["action"] == "auto_close" and entry["actor_id"] is None


def test_a_day_with_approved_parties_keeps_its_cutoff(ctx, make_run, clock):
    """Reopening it would let players untick from posted parties, and no new draft could ever be imported for it."""
    from test_approve import D2, FakeParties, approve, attach, setup_day
    run, _ = setup_day(ctx, make_run)
    attach(ctx, FakeParties())
    approve(ctx)
    row = next(r for r in ctx.db.run_days(run["id"]) if r["day"] == D2)
    before = row["cutoff_utc"]
    text = run_edit.move_cutoff(ctx, ctx.db.run(run["id"]), row, "2026-11-02 06:00")
    assert "approved parties" in text
    assert next(r for r in ctx.db.run_days(run["id"]) if r["day"] == D2)["cutoff_utc"] == before


# ---------------------------------------------------------------- plain wording

def test_the_edit_panel_speaks_of_closing_times(ctx, make_run):
    run = make_run("Event A")
    ctx.db.set_run_status(run["id"], "draft")
    _, view, text = panel(ctx)
    labels = [getattr(c, "label", None) for c in view.children]
    assert "Change closing time" in labels and "Change cutoff" not in labels
    assert "· not open yet ·" in text and "· draft ·" not in text
    assert run_edit.CutoffModal(view).title.startswith("Closing time of ")


def test_edit_examples_use_dates_that_cant_be_misread(ctx, make_run):
    import re
    make_run("Event A")
    _, view, _ = panel(ctx)
    for modal in (run_edit.CutoffModal(view), run_edit.DaysModal(view)):
        for label in modal.children:
            for text in (label.description or "", getattr(label.component, "placeholder", None) or ""):
                for day in re.findall(r"\b\d{4}-\d\d-(\d\d)\b", text):
                    assert int(day) > 12, (modal.title, text)
    modal = run_edit.CutoffModal(view)
    modal.cutoff._value = "soon"
    it = organizer()
    run_async(modal.on_submit(it))
    assert "as YYYY-MM-DD HH:MM, like 2026-12-31 20:00" in text_of(it)


def test_the_change_days_hint_says_what_new_days_get(ctx, make_run):
    make_run("Event A")
    _, view, _ = panel(ctx)
    hint = {label.text: label.description for label in run_edit.DaysModal(view).children}["Add days"]
    assert "usual closing time" in hint and "first day's party times" in hint.lower()


def test_the_panel_shows_closing_times_in_et_with_each_readers_own(ctx, make_run):
    make_run("Event A")
    _, view, content = panel(ctx)
    assert "closes " in content and " ET (your time: <t:" in content


def test_the_day_menu_shows_et_and_the_organizers_own_time(ctx, make_run):
    ctx.db.upsert_player(1, "Org", tz="Asia/Tokyo")
    run = make_run("Event A")
    row = ctx.db.run_days(run["id"])[0]
    text = run_edit._day_state_plain(ctx, run, row, "Asia/Tokyo")
    assert " ET · yours " in text and "closes" in text


def test_the_closing_time_form_names_the_organizers_clock(ctx, make_run):
    ctx.db.upsert_player(1, "Org", tz="America/Los_Angeles")
    make_run("Event A")
    _, view, _ = panel(ctx)
    modal = run_edit.CutoffModal(view)
    described = {label.text: label.description or "" for label in modal.children}
    assert any("Pacific (US)" in d for d in described.values()), described


def test_a_moved_closing_time_is_confirmed_in_et(ctx, make_run):
    make_run("Event A")
    _, view, _ = panel(ctx)
    modal = run_edit.CutoffModal(view)
    modal.cutoff._value, modal.tz._value = "2026-10-26 18:00", ""
    it = organizer()
    run_async(modal.on_submit(it))
    assert "now close Mon 26 Oct, 6:00 PM ET (your time: <t:" in text_of(it)


def test_a_long_event_keeps_the_panels_notice(ctx, make_run):
    from datetime import date
    run = make_run("Event A", start=date(2026, 11, 2), end=date(2026, 11, 15))
    text = run_edit.render(ctx, run, "2026-11-02", notice="x" * 900 + " NOTICE-END")
    assert len(text) <= 1990 and "NOTICE-END" in text and "Sun 15 Nov" in text


def test_the_closing_time_label_says_the_timezone_below_counts(ctx, make_run):
    make_run("Event A")
    _, view, _ = panel(ctx)
    labels = [label.text for label in run_edit.CutoffModal(view).children]
    assert labels[0] == "Signups close at" and "on your clock" not in " ".join(labels)


def test_the_panel_changes_the_organizers_timezone_in_place(ctx, make_run):
    make_run("Event A")
    _, view, _ = panel(ctx)
    button = next(c for c in view.children if getattr(c, "label", "") == "🕒 Your timezone")
    it = organizer()
    run_async(button.callback(it))
    picker = it.response.edits[0]["view"]
    picker.select._values = ["Asia/Tokyo"]
    back = organizer()
    run_async(picker.chosen(back))
    assert back.response.edits[0]["view"] is view and "Saved: your timezone is" in back.response.edits[0]["content"]
    assert all(" · yours " in o.description for o in view.day_select.options)


def test_the_closing_time_form_points_at_the_timezone_button(ctx, make_run):
    ctx.db.upsert_player(1, "Org", tz="America/Los_Angeles")
    make_run("Event A")
    _, view, _ = panel(ctx)
    described = {label.text: label.description or "" for label in run_edit.CutoffModal(view).children}
    assert described["Timezone"] == "Empty = your timezone, Pacific (US). 🕒 Your timezone changes it."
