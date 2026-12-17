"""Availability-only events (when2meet style): the spec, the form, the player view, the heatmap and the guards."""
from datetime import datetime, timedelta, timezone

import pytest

import discord

from bot import event_form, events, handlers, heatmap
from bot.reminders import due_reminders
from bot.views import AvailabilityView
from conftest import shown, NOW, SLOT, add_player, organizer, player, run_async

UTC = timezone.utc


def spec(**kw):
    base = {"name": "Game night", "mode": "availability", "days": ["2026-11-02", "2026-11-03"]}
    base.update(kw)
    return base


def resolve(ctx, s):
    return events.resolve(s, ctx.cfg, ctx.grid, ctx.db, NOW)


def make(ctx, **kw):
    it = organizer()
    assert run_async(handlers.submit_event(ctx, it, spec(**kw)))
    run = ctx.db.get_run(100, kw.get("name", "Game night"))
    ctx.db.set_run_status(run["id"], "open")
    return ctx.db.run(run["id"])


# ---------------------------------------------------------------- the spec

def test_an_availability_event_needs_no_fight_and_defaults_to_groups_of_eight(ctx):
    plan, errors = resolve(ctx, spec())
    assert errors == [] and plan.mode == "availability" and plan.party_size == 8
    assert "content" not in plan.spec and plan.spec["party_size"] == 8 and plan.spec["mode"] == "availability"
    assert "availability only, groups of 8" in events.describe(plan)


def test_party_size_is_checked(ctx):
    for bad in (0, 101, "8", True, 2.5):
        _, errors = resolve(ctx, spec(party_size=bad))
        assert any("party_size must be a whole number from 1 to 100" in e for e in errors), bad
    plan, errors = resolve(ctx, spec(party_size=5))
    assert errors == [] and plan.party_size == 5


def test_role_events_still_need_a_fight_and_take_no_party_size(ctx):
    _, errors = resolve(ctx, {"name": "x", "days": ["2026-11-02"]})
    assert any("Pick the fight" in e for e in errors)
    _, errors = resolve(ctx, {"name": "x", "content": "Ultima Weapon (Ultimate)", "days": ["2026-11-02"], "party_size": 8})
    assert any("party_size only applies to availability events" in e for e in errors)
    _, errors = resolve(ctx, spec(mode="bingo"))
    assert any("mode must be one of" in e for e in errors)


def test_the_run_stores_its_mode_and_size_and_the_spec_roundtrips(ctx):
    run = make(ctx, party_size=12)
    assert run["mode"] == "availability" and run["party_size"] == 12
    assert events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)["party_size"] == 12
    other = make(ctx, name="Normal", mode="roles", content="Ultima Weapon (Ultimate)")
    assert other["mode"] == "roles" and other["party_size"] is None


# ---------------------------------------------------------------- the form

def test_the_form_builds_an_availability_spec(ctx):
    d = event_form.EventDraft(name="Game night", mode="availability", party_size="6", days=["2026-11-02"])
    assert d.ready() and d.to_spec() == {"version": 1, "name": "Game night", "mode": "availability", "party_size": 6,
                                         "days": ["2026-11-02"]}
    roles = event_form.EventDraft(name="x", content="Ultima Weapon (Ultimate)", days=["2026-11-02"])
    assert roles.to_spec()["content"] == "Ultima Weapon (Ultimate)" and "mode" not in roles.to_spec()
    assert not event_form.EventDraft(name="x", days=["2026-11-02"]).ready()           # roles mode needs a fight


def test_the_basics_modal_sets_the_type_and_size(ctx):
    it = organizer()
    run_async(handlers.run_create(ctx, it))
    view = it.response.sent[0]["view"]
    modal = event_form.BasicsModal(view)
    modal.name._value, modal.size._value, modal.dates._value = "Game night", "6", "2026-11-02 to 2026-11-03"
    modal.kind._values, modal.content._values = ["availability"], []
    run_async(modal.on_submit(organizer()))
    assert view.draft.mode == "availability" and view.draft.party_size == "6" and view.draft.content == ""
    assert view.plan is not None and view.plan.party_size == 6


# ---------------------------------------------------------------- what players see

def test_players_only_get_days_and_slots(ctx):
    run = make(ctx)
    view = AvailabilityView(ctx, run, 1, "P1")
    kinds = {type(c).__name__ for c in view.children}
    assert kinds == {"DaySelect", "SlotSelect", "DoneButton", "TimezoneButton"}
    text = view.render()
    assert "Looking for groups of 8" in text and "No roles" not in text and "Prog" not in text
    view.slot_select._values = [SLOT]
    run_async(view.slot_select.callback(player(1)))
    assert ctx.db.ticked_keys(run["id"], 1) == [SLOT]


def test_limits_and_myschedule_for_an_availability_event(ctx):
    run = make(ctx)
    it = player(1)
    run_async(handlers.limits(ctx, it, 1, None, None))
    assert "no limits to set" in it.text
    ctx.db.upsert_player(1, "P1", now=NOW)
    ctx.db.set_day_availability(run["id"], 1, "2026-11-02", [SLOT])
    mine = player(1)
    run_async(handlers.myschedule(ctx, mine))
    assert "availability only" in shown(mine) and "ticked 5:00 PM ET (your time: <t:" in shown(mine) and "Roles" not in shown(mine)


# ---------------------------------------------------------------- the organizer's view

def test_status_counts_people_per_slot_and_groups(ctx):
    run = make(ctx, party_size=3)
    for uid in (1, 2, 3):
        ctx.db.upsert_player(uid, f"P{uid}", now=NOW)
        ctx.db.set_day_availability(run["id"], uid, "2026-11-02", [SLOT, "2026-11-02T18:30"] if uid < 3 else [SLOT])
    it = organizer()
    run_async(handlers.run_status(ctx, it))                         # the grid card
    card = it.response.sent[0]["embed"]
    assert "3 people" in card.description and "groups of 3" in card.description
    lines = card.fields[0].value.split("\n")
    assert "`5:00 PM` 🟩 3" in lines and "`6:30 PM` 🟨 2" in lines
    one = organizer()
    run_async(handlers.run_status(ctx, one, None, "2026-11-02"))
    assert "5:00 PM ET: P1, P2, P3" in one.text and "6:30 PM ET: P1, P2" in one.text


def test_status_after_the_cutoff_still_works(ctx, clock):
    run = make(ctx)
    ctx.db.upsert_player(1, "P1", now=NOW)
    ctx.db.set_day_availability(run["id"], 1, "2026-11-02", [SLOT])
    clock["now"] = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    it = organizer()
    run_async(handlers.run_status(ctx, it))
    assert "1 people" in it.response.sent[0]["embed"].description


def test_roles_only_commands_refuse_an_availability_event(ctx):
    make(ctx)
    for call in (lambda it: handlers.draft_export(ctx, it), lambda it: handlers.draft_confirm(ctx, it),
                 lambda it: handlers.draft_approve(ctx, it), lambda it: handlers.party_dashboard(ctx, it),
                 lambda it: handlers.draft_import(ctx, it, SimpleAttachment())):
        it = organizer()
        run_async(call(it))
        assert "only collects availability" in it.text


class SimpleAttachment:
    size, filename = 10, "draft.json"

    async def read(self):
        return b"{}"


def test_no_export_reminders_for_an_availability_event(ctx):
    make(ctx)
    assert due_reminders(ctx.db, datetime(2026, 11, 2, 6, 0, tzinfo=UTC), ctx.cfg) == []


# ---------------------------------------------------------------- a menu left open while the event changes

def test_a_menu_left_open_after_the_event_was_deleted_says_so(ctx):
    run = make(ctx)
    ctx.db.upsert_player(1, "P1", now=NOW)
    view = AvailabilityView(ctx, run, 1, "P1")
    ctx.db.delete_run(run["id"])
    for item in (view.slot_select, view.day_select):                               # any control, not just the first
        it = player(1)
        assert run_async(view.interaction_check(it)) is False
        assert "no longer exists" in it.response.edits[-1]["content"] and it.response.edits[-1]["view"] is None


def test_a_menu_follows_days_removed_while_it_is_open(ctx):
    run = make(ctx)                                                               # two days
    ctx.db.upsert_player(1, "P1", now=NOW)
    view = AvailabilityView(ctx, run, 1, "P1")
    first, second = view.days
    view.day = first
    ctx.db.remove_days(run["id"], [first])
    assert run_async(view.interaction_check(player(1))) is True
    assert view.days == [second] and view.day == second
    view.sync()                                                                   # no KeyError for the removed day


def test_ticks_past_the_menu_survive_a_click(ctx, make_run):
    """An older event with more than 25 slots a day: the menu shows 25, and a click keeps the ticks it can't show."""
    from bot.views import AvailabilityView
    run = make_run()
    day = "2026-11-02"
    with ctx.db.conn:                                                   # 20 more short slots that day
        for i in range(20):
            ctx.db.conn.execute("INSERT INTO slots (run_id, slot_key, start_utc, minutes) VALUES (?, ?, ?, 30)",
                                (run["id"], f"{day}T07:{i:02d}", f"{day}T11:{i:02d}:00+00:00"))
    keys = [s["slot_key"] for s in ctx.db.run_slots(run["id"]) if s["slot_key"][:10] == day]
    assert len(keys) > 25
    add_player(ctx, run, 1, ["melee"], 0, [keys[0], keys[-1]])
    view = AvailabilityView(ctx, run, 1, "P1")
    view.day = day
    view.sync()
    view.slot_select._values = [keys[1]]
    view.slot_select._selected_values = [keys[1]]
    run_async(view.slot_select.callback(player(1)))
    assert sorted(ctx.db.ticked_keys(run["id"], 1)) == sorted([keys[1], keys[-1]])


@pytest.mark.parametrize("availability_only", [True, False])
def test_the_header_says_a_closed_day_is_closed(ctx, make_run, clock, availability_only):
    from bot.views import AvailabilityView
    run = make(ctx) if availability_only else make_run(per_day=True)
    clock["now"] = (datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc) if availability_only    # past 11-02's last slot
                    else datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc))                 # past its cutoff
    view = AvailabilityView(ctx, ctx.db.run(run["id"]), 1, "P1")
    view.day = "2026-11-02"
    head = view.render().split("\n")[1 if not availability_only and "⚠" in view.render().split("\n")[0] else 0]
    assert "Editing **Mon 02 Nov** (closed)" in head


# ---------------------------------------------------------------- bare bones: no cutoffs, no snapshots

def test_an_availability_day_is_open_until_its_last_slot(ctx):
    plan, errors = resolve(ctx, spec(first_start="17:00", last_start="20:00", slot_minutes=90))
    assert errors == [] and plan.cutoffs["2026-11-02"] == plan.days[0].slots[-1].start_utc


def test_availability_events_refuse_a_cutoff(ctx):
    _, errors = resolve(ctx, spec(cutoff={"time": "20:00", "days_before": 1}))
    assert any("no closing time" in e for e in errors)
    _, errors = resolve(ctx, spec(days=[{"date": "2026-11-02", "cutoff_at": "2026-11-01 18:00"}]))
    assert any("no closing time" in e for e in errors)


def test_a_stored_availability_spec_with_a_cutoff_still_resolves(ctx):
    plan, errors = events.resolve(spec(cutoff={"time": "20:00", "days_before": 1}), ctx.cfg, ctx.grid, ctx.db,
                                  NOW, stored=True)
    assert errors == [] and plan.cutoffs["2026-11-02"] == plan.days[0].slots[-1].start_utc


def test_no_snapshot_is_taken_for_an_availability_day(ctx, clock):
    from bot import run_edit
    from bot.snapshots import take_due_snapshots
    run = make(ctx)
    clock["now"] = datetime(2026, 11, 4, tzinfo=UTC)                # every slot is over
    assert take_due_snapshots(ctx.db, clock["now"], ctx.cfg) == []
    run_edit.close_event(ctx, ctx.db.run(run["id"]))
    assert all(r["snapshot_utc"] is None for r in ctx.db.run_days(run["id"]))


def test_a_player_can_still_tick_after_the_old_evening_before_cutoff(ctx, clock):
    from bot.services import open_days
    run = make(ctx)
    clock["now"] = datetime(2026, 11, 2, 12, tzinfo=UTC)            # past 23:59 the evening before, before the slots
    assert [d["day"] for d in open_days(ctx, ctx.db.run(run["id"]))] == ["2026-11-02", "2026-11-03"]


def test_migration_opens_older_availability_days_until_their_last_slot(unmigrated_url, tmp_path):
    import shutil
    import psycopg
    from conftest import dashboard_migrate as mig
    folder = tmp_path / "upto_0033"
    folder.mkdir()
    for f in mig.MIGRATIONS_DIR.glob("[0-9]*.sql"):
        if int(f.name[:4]) <= 33:
            shutil.copy(f, folder)
    with psycopg.connect(unmigrated_url, autocommit=True) as conn:
        mig.apply_migrations(conn, folder)
        conn.execute("INSERT INTO fights (id, name, short_name) VALUES (1, 'F', 'F')")
        for rid, mode in ((1, "availability"), (2, "roles")):
            conn.execute("INSERT INTO runs (id, guild_id, name, fight_id, start_date, end_date, signup_deadline_utc, "
                         "status, created_by, created_utc, mode) VALUES (%s, '100', %s, 1, '2026-11-02', '2026-11-02', "
                         "'x', 'open', '1', 'x', %s)", (rid, f"r{rid}", mode))
            conn.execute("INSERT INTO run_days (run_id, day, cutoff_utc, planned_cutoff_utc) "
                         "VALUES (%s, '2026-11-02', '2026-11-02T04:59:00+00:00', '2026-11-02T04:59:00+00:00')", (rid,))
            for key, start in (("2026-11-02T17:00", "2026-11-02T22:00:00+00:00"),
                               ("2026-11-02T20:00", "2026-11-03T01:00:00+00:00")):
                conn.execute("INSERT INTO slots (run_id, slot_key, start_utc, minutes) VALUES (%s, %s, %s, 90)",
                             (rid, key, start))
        mig.apply_migrations(conn)
        rows = conn.execute("SELECT run_id, cutoff_utc, planned_cutoff_utc FROM run_days ORDER BY run_id").fetchall()
        assert rows == [(1, "2026-11-03T01:00:00+00:00", "2026-11-03T01:00:00+00:00"),
                        (2, "2026-11-02T04:59:00+00:00", "2026-11-02T04:59:00+00:00")]


# ---------------------------------------------------------------- menu, form and panel without cutoffs

def test_started_slots_leave_the_menu_but_keep_their_ticks(ctx, clock):
    run = make(ctx, first_start="17:00", last_start="20:00", slot_minutes=90)
    ctx.db.upsert_player(5, "P5", now=NOW)
    ctx.db.set_day_availability(run["id"], 5, "2026-11-02", ["2026-11-02T17:00", "2026-11-02T20:00"])
    clock["now"] = datetime(2026, 11, 2, 23, tzinfo=UTC)          # 18:00 in New York: 17:00 has started
    view = AvailabilityView(ctx, ctx.db.run(run["id"]), 5, "P5")
    view.day = "2026-11-02"
    view.sync()
    assert [o.value for o in view.slot_select.options] == ["2026-11-02T18:30", "2026-11-02T20:00"]
    view.slot_select._values = ["2026-11-02T18:30"]
    view.slot_select._selected_values = ["2026-11-02T18:30"]
    run_async(view.slot_select.callback(player(5)))
    assert sorted(ctx.db.ticked_keys(run["id"], 5)) == ["2026-11-02T17:00", "2026-11-02T18:30"]


def test_the_form_has_no_cutoff_step_for_availability(ctx):
    view = event_form.EventFormView(ctx, 1)
    labels = lambda: [getattr(c, "label", None) for c in view.children]       # noqa: E731
    assert "3 Signups close" in labels()
    view.draft.mode = "availability"
    view.draft.cutoff_time = "20:00"                                          # typed while it was a raid event
    view.draft.overrides = {"2026-11-02": {"cutoff_at": "2026-11-01 18:00"}}
    view.sync()
    assert "3 Signups close" not in labels() and "3 When & where it opens" in labels()
    spec = view.draft.to_spec()
    assert "cutoff" not in spec and all(not isinstance(d, dict) or "cutoff_at" not in d for d in spec["days"])
    assert "cutoff_at" not in event_form.DayModal(view, "2026-11-02").items


def test_the_panel_of_an_availability_event_has_no_day_buttons(ctx):
    from bot import run_edit
    run = make(ctx)
    labels = [getattr(c, "label", None) for c in run_edit.RunEditView(ctx, run["id"], 1).children]
    assert not {"Close this day now", "Reopen this day", "Change cutoff"} & set(labels)
    assert {"Edit details", "Change days", "Cancel event"} <= set(labels)
