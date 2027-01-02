"""Parties built by hand: the editor opens on a slot with no party, creates one, filters who it lists, deletes empty ones."""
from bot import slot_editor
from conftest import add_player, organizer, player, run_async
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
    modal.targets[0]._values = [target]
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
    from bot.services import checkpoint_name
    five = checkpoint_name(ctx.db.checkpoints(run["fight_id"]), 5)
    assert f"Filter: Main tank, prog ≥ {five}" in view.render() and "1 match" in view.render()
    modal = slot_editor.FilterModal(view)
    modal.lo._values, modal.hi._values = ["8"], ["2"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.f_min is None and view.f_max is None


def test_an_empty_party_is_deleted_at_once(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pid = ctx.db.active_slot_parties(slot)[0]["id"]
    pick(view, view.action_select, "delete_party")
    assert [o.label for o in view.subject_select.options] == ["Party 1 · 0 player(s)"]
    pick(view, view.subject_select, str(pid))
    click(view, slot_editor.StageButton)
    assert ctx.db.active_slot_parties(slot) == [] and "Deleted party 1" in view.render()


def test_a_party_with_players_is_deleted_with_a_reason_they_can_read_afterwards(ctx, make_run, clock):
    from bot import party_views
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pid = ctx.db.active_slot_parties(slot)[0]["id"]
    pick(view, view.action_select, "add")
    pick(view, view.subject_select, str(pid))
    pick(view, view.object_select, "1")
    click(view, slot_editor.StageButton)
    press_apply(view)
    chan.sent.clear()
    pick(view, view.action_select, "delete_party")
    pick(view, view.subject_select, str(pid))
    it = click(view, slot_editor.StageButton)
    modal = it.response.modals[0]
    assert ctx.db.active_slot_parties(slot)                                     # nothing happens before the reason
    modal.code._values = ["cant_make_it"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert ctx.db.active_slot_parties(slot) == [] and "Deleted party 1" in view.render()
    assert chan.threads[7000].thread_deleted                                    # its own thread went with it
    note = next(m for m in chan.sent if "<@1>" in (m["content"] or ""))
    assert "cancelled" in note["content"] and note["view"] is not None
    [change] = [c for c in ctx.db.conn.execute("SELECT * FROM party_changes WHERE kind = 'remove'").fetchall()]
    assert change["party_id"] is None and change["player_id"] == "1"            # the log outlives the party
    target = player(1)
    run_async(party_views.show_reason(ctx, target, change["id"]))
    assert "You were taken out because the party was cancelled" in target.text and "Can't make it" in target.text
    boss = organizer(user_id=500)
    run_async(party_views.show_reason(ctx, boss, change["id"]))
    assert "<@1> was taken out" in boss.text and "You were" not in boss.text
    other = player(2)
    run_async(party_views.show_reason(ctx, other, change["id"]))
    assert "not about you" in other.text


def test_lists_longer_than_25_are_paged_not_cut(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    for n in range(100, 140):
        add_player(ctx, run, n, ["melee"], 3, [S2])
    view = editor(ctx, slot)
    pick(view, view.action_select, "add")
    more = view.object_select.options[-1]
    assert more.value == slot_editor.MORE and more.label == "More… (page 1/2)"
    seen = set()
    for _ in range(2):
        seen |= {o.value for o in view.object_select.options
                 if o.value not in ("-", slot_editor.ANYONE, slot_editor.MORE)}
        assert len(view.object_select.options) <= 25
        pick(view, view.object_select, slot_editor.MORE)
    assert {str(n) for n in range(100, 140)} <= seen                              # nobody is lost behind the cap
    assert view.page == 0                                                          # and it wraps around


def test_the_organizer_chooses_the_role_a_player_sits(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pid = ctx.db.active_slot_parties(slot)[0]["id"]
    pick(view, view.action_select, "add")
    pick(view, view.subject_select, str(pid))
    pick(view, view.object_select, "4")                                           # main_tank / melee
    assert "automatic" in view.render()
    modal = slot_editor.RoleModal(view)
    modal.role._values = ["melee"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.role_pick == "melee" and "**Melee**" in view.render()
    click(view, slot_editor.StageButton)
    assert view.ops[-1]["role"] == "melee" and view.role_pick is None            # used once, then back to automatic
    press_apply(view)
    assert [(m["discord_id"], m["role"]) for m in ctx.db.party_members(pid)] == [("4", "melee")]
    pick(view, view.action_select, "swap")
    pick(view, view.subject_select, "4")
    pick(view, view.object_select, "3")
    modal = slot_editor.RoleModal(view)
    modal.role._values = ["caster"]
    run_async(modal.on_submit(organizer(user_id=500)))
    run_async(view.stage(organizer(user_id=500), text="needed a caster"))
    assert view.ops[-1]["role"] == "caster"


def test_a_player_picked_with_someone_else_is_not_listed_twice(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    pick(view, view.action_select, "add")
    view.anyone = ("3", "Player 3")                                              # already in the list as a ticked player
    view.refresh()
    values = [o.value for o in view.object_select.options]
    assert len(values) == len(set(values))
    view.f_scope = "run"
    view.anyone = ("5", "Player 5")                                              # signed up for another slot
    view.refresh()
    values = [o.value for o in view.object_select.options]
    assert len(values) == len(set(values)) and "5" in values


def test_the_party_filter_narrows_the_lists_of_seated_players(ctx, make_run, clock):
    from test_party_edit import two_parties
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    view = editor(ctx, slot)
    pick(view, view.action_select, "remove")
    everyone = {o.value for o in view.subject_select.options}
    assert everyone == {str(n) for n in range(1, 17)}
    modal = slot_editor.FilterModal(view)
    modal.role._values, modal.lo._values, modal.hi._values = ["-"], ["-"], ["-"]
    modal.party._values, modal.scope._values = [str(parties[1])], ["slot"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.f_party == parties[1] and "Party 2" in view.render()
    assert {o.value for o in view.subject_select.options} == {str(n) for n in range(9, 17)}
    view.f_role = "main_tank"                                                      # party and role together
    view.refresh()
    assert len(view.subject_select.options) == 1
    view.f_role, view.f_party = None, None
    view.refresh()
    assert {o.value for o in view.subject_select.options} == everyone


def test_with_more_than_24_parties_the_party_filter_is_typed(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    for _ in range(26):
        ctx.db.create_manual_party(slot, "500", ctx.now(), 2)
    modal = slot_editor.FilterModal(view)
    assert modal.by_number and not hasattr(modal.party, "options")
    modal.role._values, modal.lo._values, modal.hi._values, modal.scope._values = ["-"], ["-"], ["-"], ["slot"]
    modal.party._value = "26"
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.f_party == ctx.db.parties_of_slot(slot)[25]["id"] and view.filter_text() == "Party 26"
    modal = slot_editor.FilterModal(view)
    assert modal.party.default == "26"
    modal.role._values, modal.lo._values, modal.hi._values, modal.scope._values = ["-"], ["-"], ["-"], ["slot"]
    modal.party._value = "99"
    run_async(modal.on_submit(organizer(user_id=500)))
    assert view.f_party is None and "There is no party 99" in view.notice


def test_the_player_picker_names_the_prog_point(ctx, make_run, clock):
    from bot.services import checkpoint_name
    run, slot, chan = setup(ctx, make_run)
    view = editor(ctx, slot)
    make_party(view)
    pick(view, view.action_select, "add")
    labels = [o.label for o in view.object_select.options]
    cps = ctx.db.checkpoints(run["fight_id"])
    assert any(lab.endswith(f" · {checkpoint_name(cps, 8)}") for lab in labels)
    assert not any("prog " in lab for lab in labels)
    assert checkpoint_name(cps, 8).startswith("P") and not checkpoint_name(cps, 8)[0].isdigit()
