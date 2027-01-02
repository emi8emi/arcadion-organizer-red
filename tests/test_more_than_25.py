"""Dropdowns filled from data stay complete past Discord's 25 options (bot/paged_select.py)."""
from datetime import date
from types import SimpleNamespace

from bot import dashboard, event_form, fflogs_test, hub, run_edit, slot_editor
from bot.paged_select import BACK, NEXT
from bot.services import checkpoint_name
from bot.views import AvailabilityView, RunPickerView
from conftest import S2, organizer, player, run_async


def every(select, it=player(1)):
    """Turn through all pages; every value seen, in order."""
    seen = []
    while True:
        assert 1 <= len(select.options) <= 25
        values = [o.value for o in select.options]
        seen += [v for v in values if v not in (NEXT, BACK)]
        if NEXT not in values:
            return seen
        select._values = [NEXT]
        run_async(select.callback(it))


def choose(select, value, it):
    select._values = [value]
    run_async(select.callback(it))


def test_every_party_of_a_big_day_is_on_the_dashboard(ctx, make_run):
    run = make_run(status="closed")
    with ctx.db.conn:
        slot = ctx.db.conn.execute("SELECT id FROM slots WHERE slot_key = ?", (S2,)).fetchone()["id"]
        for i in range(40):
            ctx.db.conn.execute("INSERT INTO parties (run_id, slot_id, party_index, status, target_idx) "
                                "VALUES (?, ?, ?, 'confirmed', 0)", (run["id"], slot, i))
    days = [d["day"] for d in ctx.db.run_days(run["id"])]
    view = dashboard.DashboardView(ctx, run, days, S2[:10], 500)
    run_async(view.load())
    select = next(c for c in view.children if isinstance(c, dashboard.PartySelect))
    assert len(set(every(select))) == 40
    last = select.options[0].value
    it = organizer(user_id=500)
    choose(select, last, it)
    assert view.selected == int(last) and it.response.edits


def test_the_event_picker_offers_every_open_event():
    picked = []

    async def on_pick(interaction, run):
        picked.append(run["id"])
    view = RunPickerView([{"id": i, "name": f"Event {i}"} for i in range(30)], 1, on_pick)
    assert len(every(view.select)) == 30
    choose(view.select, "29", player(1))
    assert picked == [29]


def long_event(ctx, make_run):
    ctx.cfg["max_run_days"] = 40
    return make_run("Long", start=date(2026, 11, 1), end=date(2026, 11, 30), per_day=True)


def test_a_long_event_keeps_all_its_days(ctx, make_run):
    run = long_event(ctx, make_run)
    days = [d["day"] for d in ctx.db.run_days(run["id"])]
    ctx.db.upsert_player(5, "Ann", roles=["melee"], prog_index=0, fight_id=1)
    signup = AvailabilityView(ctx, run, 5, "Ann")
    assert every(signup.day_select) == days
    choose(signup.day_select, days[-1], player(5))
    assert signup.day == days[-1] and days[-1] in [o.value for o in signup.day_select.options if o.default]
    panel = hub.HubView(ctx, run["id"], 500, 100)
    assert every(next(c for c in panel.children if isinstance(c, hub.DaySelect))) == days
    edit = run_edit.RunEditView(ctx, run["id"], 500)
    assert every(edit.day_select) == days
    choose(edit.day_select, days[-1], organizer(user_id=500))
    assert edit.day == days[-1]
    form = run_edit.DaysModal(edit)
    assert [o.value for s in form.remove for o in s.options] == days
    form.add._value = ""
    form.remove[1]._values = [days[-1]]
    run_async(form.on_submit(organizer(user_id=500)))
    assert len(ctx.db.run_days(run["id"])) == 29 and edit.day == days[0]


def more_checkpoints(ctx):
    with ctx.db.conn:
        have = len(ctx.db.checkpoints(1))
        for i in range(have, 30):
            ctx.db.conn.execute("INSERT INTO checkpoints (fight_id, idx, phase, name) VALUES (1, ?, 'P9', ?)", (i, f"Point {i}"))
    return ctx.db.checkpoints(1)


def test_a_fight_with_many_prog_points(ctx, make_run):
    run, cps = make_run(), more_checkpoints(ctx)
    signup = AvailabilityView(ctx, run, 5, "Ann")
    assert every(signup.prog_select) == [str(c["idx"]) for c in cps]
    choose(signup.prog_select, "29", player(5))
    assert ctx.db.get_player("5", 1)["prog_index"] == 29

    made = []

    async def make_party(interaction, target):
        made.append(target)
    owner = SimpleNamespace(ctx=ctx, fight_id=lambda: 1, standby=lambda: [], make_party=make_party)
    form = slot_editor.NewPartyModal(owner)
    assert len([o for s in form.targets for o in s.options]) == 30
    form.targets[0]._values, form.targets[1]._values = [form.mid], ["28"]                 # the suggestion is still ticked
    run_async(form.on_submit(organizer()))
    assert made == [28]


def test_the_player_filter_takes_a_typed_prog_point_when_there_are_many(ctx, make_run):
    run, cps = make_run(), more_checkpoints(ctx)
    slot = ctx.db.conn.execute("SELECT id FROM slots WHERE slot_key = ?", (S2,)).fetchone()["id"]
    it = organizer(user_id=500)
    run_async(slot_editor.open_slot_panel(ctx, it, slot))
    view = it.response.sent[0]["view"]
    form = slot_editor.FilterModal(view)
    form.lo._value, form.hi._value = "28", "30"
    run_async(form.on_submit(organizer(user_id=500)))
    assert (view.f_min, view.f_max) == (27, 29) and checkpoint_name(cps, 27) in view.render()
    assert slot_editor.FilterModal(view).lo.default == "28"


def test_a_new_event_finds_its_fight_by_name_when_there_are_many(ctx):
    with ctx.db.conn:
        for i in range(30):
            ctx.db.conn.execute("INSERT INTO fights (name, short_name) VALUES (?, ?)", (f"Fight {i:02}", f"F{i:02}"))
    view = event_form.EventFormView(ctx, 500)
    form = event_form.BasicsModal(view)
    form.name._value, form.dates._value, form.content._value = "New", "2026-12-28", "f29"
    run_async(form.on_submit(organizer(user_id=500)))
    assert view.draft.content == "Fight 29"


def test_all_characters_are_offered_in_the_fflogs_test():
    done = []

    async def redraw(interaction):
        done.append(True)
    members = {str(u): 10 * u for u in range(1, 5)}
    chars = lambda db, did: [{"id": 10 * int(did) + n, "name": f"C{n}", "world": "Odin"} for n in range(8)]      # noqa: E731
    original, fflogs_test.ch.list_characters = fflogs_test.ch.list_characters, chars
    try:
        view = fflogs_test.TestSetupView.__new__(fflogs_test.TestSetupView)
        fflogs_test.discord.ui.View.__init__(view)
        view.ctx, view.user_id, view.members, view.names = SimpleNamespace(db=None), "1", members, {}
        view.fights, view.fight_id, view.past, view.pf, view.scenario, view.asked = [(1, "UWU")], 1, None, [], None, None
        view.redraw = redraw
        view.sync()
        assert len(every(view.chars)) == 32
        view.chars._values = ["4:47"]
        run_async(view.chars.callback(player(1)))
        assert members["4"] == 47 and members["1"] == 10 and done
    finally:
        fflogs_test.ch.list_characters = original
