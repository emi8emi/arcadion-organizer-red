"""Parties built by hand: the editor opens on a slot with no party, creates one, filters who it lists, deletes empty ones."""
from bot import slot_editor
from conftest import add_player, organizer, run_async
from test_approve import D2, S2, attach
from test_party_actions import Channel, press_apply
from test_party_edit import click, editor, pick


def slot_of(ctx, run):
    return next(x["id"] for x in ctx.db.slots_on(run["id"], D2) if x["slot_key"] == S2)


def setup(ctx, make_run):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank"], 2, [S2])
    add_player(ctx, run, 2, ["regen", "shield"], 5, [S2])
    add_player(ctx, run, 3, ["melee"], 8, [S2])
    add_player(ctx, run, 4, ["main_tank", "melee"], 8, [S2])
    add_player(ctx, run, 5, ["caster"], 1, [])                       # signed up for another slot only
    ctx.db.set_day_availability(run["id"], "5", "2026-11-03", ["2026-11-03T17:00"])
    chan = Channel()
    attach(ctx, chan)
    return run, slot_of(ctx, run), chan


def make_party(view, target="2"):
    modal = slot_editor.NewPartyModal(view)
    modal.target._values = [target]
    it = organizer(user_id=500)
    run_async(modal.on_submit(it))
    return it


def test_the_editor_opens_on_a_slot_without_parties_and_creates_one(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    it = organizer(user_id=500)
    run_async(slot_editor.open_slot_panel(ctx, it, slot))
    assert "Edit slot" in it.text and it.response.sent[0]["view"] is not None
    view = it.response.sent[0]["view"]
    make_party(view)
    [party] = ctx.db.active_slot_parties(slot)
    assert party["status"] == "confirmed" and party["party_index"] == 0 and party["target_idx"] == 2
    assert ctx.db.party(party["id"])["thread_id"] and party["id"] and ctx.db.party(party["id"])["message_id"] is not None
    assert [c["kind"] for c in ctx.db.party_changes(party["id"])] == ["create"]
    assert "Created party 1" in view.render() and "short by 8" in " ".join(o.label for o in view.subject_select.options)


def test_a_manual_party_is_filled_with_the_editor_and_numbers_continue(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pick(view, view.action_select, "add")
    pick(view, view.subject_select, str(ctx.db.active_slot_parties(slot)[0]["id"]))
    pick(view, view.object_select, "1")
    click(view, slot_editor.StageButton)
    done = press_apply(view)
    assert "joins party 1" in done.text
    assert [m["discord_id"] for m in ctx.db.party_members(ctx.db.active_slot_parties(slot)[0]["id"])] == ["1"]
    make_party(view, "3")
    assert [p["party_index"] for p in ctx.db.active_slot_parties(slot)] == [0, 1]


def test_filters_narrow_the_lists_by_role_prog_and_scope(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    assert [d for d, _, _ in view.candidates()] == ["3", "4", "2", "1"]           # best prog first, only who ticked
    view.f_role = "main_tank"
    assert [d for d, _, _ in view.candidates()] == ["4", "1"]
    view.f_min = 5
    assert [d for d, _, _ in view.candidates()] == ["4"]
    view.f_role, view.f_min = None, None
    view.f_max = 5
    assert [d for d, _, _ in view.candidates()] == ["2", "1"]
    view.f_max, view.f_scope = None, "run"
    assert "5" in [d for d, _, _ in view.candidates()]                              # signed up for the event, not this slot


def test_the_filter_modal_sets_the_filters_and_the_list_text_says_so(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pick(view, view.action_select, "add")
    modal = slot_editor.FilterModal(view)
    modal.role._values, modal.lo._values, modal.hi._values, modal.scope._values = ["main_tank"], ["5"], ["-"], ["slot"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert (view.f_role, view.f_min, view.f_max) == ("main_tank", 5, None)
    assert "Filter: Main tank, prog ≥ 5" in view.render() and "1 match" in view.render()
    modal = slot_editor.FilterModal(view)
    modal.lo._values, modal.hi._values = ["8"], ["2"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.f_min is None and view.f_max is None


def test_only_an_empty_party_can_be_deleted(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pid = ctx.db.active_slot_parties(slot)[0]["id"]
    pick(view, view.action_select, "add")
    pick(view, view.subject_select, str(pid))
    pick(view, view.object_select, "1")
    click(view, slot_editor.StageButton)
    press_apply(view)
    pick(view, view.action_select, "delete_party")
    assert [o.value for o in view.subject_select.options] == ["-"]                # it has a player: nothing to delete
    assert not ctx.db.delete_empty_party(pid)
    make_party(view, "3")
    pick(view, view.action_select, "delete_party")
    empty = [o.value for o in view.subject_select.options]
    assert len(empty) == 1 and empty != [str(pid)]
    pick(view, view.subject_select, empty[0])
    click(view, slot_editor.StageButton)
    assert [p["id"] for p in ctx.db.active_slot_parties(slot)] == [pid] and "Deleted the empty party 2" in view.render()
