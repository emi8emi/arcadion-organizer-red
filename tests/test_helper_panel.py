"""/helper: the hub of helpers, one helper's page, players who need support, and the helper role."""
from types import SimpleNamespace

from bot import handlers, helper_panel
from bot.solver_io import build_signups, fingerprint
from conftest import organizer, player, run_async
from test_handlers import SLOT, fill_one_party

CY = SimpleNamespace(id=3, display_name="Cy", bot=False)


def open_panel(ctx, user=None):
    it = user or organizer(user_id=500)
    run_async(helper_panel.start(ctx, it))
    return it, it.response.sent[0].get("view")


def subpage(ctx, label):
    return press(open_panel(ctx)[1], label).response.edits[-1]["view"]


def add(ctx, people, fights=("1",)):
    modal = helper_panel.AddHelpersModal(open_panel(ctx)[1])
    modal.who._values = list(people)
    for part in modal.fights:
        part._values = [v for v in fights if v in {o.value for o in part.options}]
    it = organizer(user_id=500)
    run_async(modal.on_submit(it))
    return it


def page(ctx, did, by=500):
    return helper_panel.HelperPage(ctx, organizer(user_id=by), did)


def pick(view, item, values):
    item._values = values
    it = organizer(user_id=500)
    run_async(item.callback(it))
    return it


def press(view, label):
    it = organizer(user_id=500)
    run_async(next(c for c in view.children if getattr(c, "label", None) == label).callback(it))
    return it


def exported(ctx, run, extra=()):
    return {p["id"]: p for p in build_signups(ctx.db, run, ctx.cfg, None, None, extra)[0]["players"]}


def test_only_organizers_get_the_panel(ctx):
    it = player(4)
    run_async(helper_panel.start(ctx, it))
    assert "Only organizers" in it.text and not it.response.sent[0].get("view")


def second_fight(ctx):
    with ctx.db.conn:
        return ctx.db.conn.execute("INSERT INTO fights (name, short_name) VALUES ('The Epic', 'TEA') RETURNING id").fetchone()["id"]


def test_adding_and_removing_helpers_feeds_the_export(ctx, make_run):
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT)
    assert "Nobody yet" in open_panel(ctx)[1].text()
    done = add(ctx, [CY, SimpleNamespace(id=9, display_name="Bot", bot=True)])
    assert "Added for UWU: <@3>" in done.text and "<@9>" not in done.text
    assert exported(ctx, run)["3"]["helper"] is True
    hub = open_panel(ctx)[1]
    assert [o.value for o in hub.pick.options] == ["3"]
    gone = press(pick(hub, hub.pick, ["3"]).response.edits[-1]["view"], "Remove as helper")
    assert "was removed as a helper" in gone.text and exported(ctx, run)["3"]["helper"] is False


def test_a_helper_is_edited_per_fight(ctx, make_run):
    make_run(status="closed")
    tea = second_fight(ctx)
    add(ctx, [CY], ("1", str(tea)))
    assert "<@3> · UWU, TEA" in open_panel(ctx)[1].text()
    v = page(ctx, "3")
    it = pick(v, v.fights, [str(tea)])
    assert ctx.db.helper_ids(1, 100) == set() and ctx.db.helper_ids(tea, 100) == {"3"} and "Saved" in it.text
    assert ctx.db.helper_ids(tea, 200) == set()
    hub = open_panel(ctx)[1]
    assert "1 person" in hub.text() and "⚠ no roles or prog yet for TEA" in hub.text()
    assert "Nobody yet" in pick(hub, hub.filter, ["1"]).text


def test_more_than_25_fights_all_stay_reachable(ctx, make_run):
    make_run(status="closed")
    with ctx.db.conn:
        for i in range(40):
            ctx.db.conn.execute("INSERT INTO fights (name, short_name) VALUES (?, ?)", (f"Fight {i:02}", f"F{i:02}"))
    last = str(ctx.db.fights()[-1]["id"])
    assert "Added for UWU, F39" in add(ctx, [CY], ("1", last)).text
    assert "Pick at least one fight" in add(ctx, [CY], ()).text
    hub = open_panel(ctx)[1]
    pick(hub, hub.filter, ["page:next"])
    assert "<@3> · F39" in pick(hub, hub.filter, [last]).text
    v = page(ctx, "3")                                                # ticked on page 1, and one more on page 2
    pick(v, v.fights, ["1", "page:next"])
    pick(v, v.fights, [last, str(int(last) - 1)])
    assert all(ctx.db.helper_ids(int(f), 100) == {"3"} for f in ("1", last, int(last) - 1))
    ctx.db.set_support_need(int(last), 100, 3, 1, False, 500, ctx.now())
    needs = helper_panel.NeedsSupportPage(ctx, organizer(user_id=500))
    pick(needs, needs.fight_select, ["page:next"])
    assert "<@3> ×1" in pick(needs, needs.fight_select, [last]).text and needs.fight_select.at == 1


def test_the_hub_has_pages_and_stays_within_a_message(ctx, make_run):
    make_run(status="closed")
    for i in range(23):
        uid = 900_000_000_000_000_000 + i
        ctx.db.grant_helper(1, 100, uid, 500, ctx.now())
        ctx.db.set_support_need(1, 100, uid + 500, 1, False, 500, ctx.now())
    hub = open_panel(ctx)[1]
    needs = subpage(ctx, "🆘 Needs support")
    for uid in range(40, 47):
        ctx.db.set_support_need(1, 100, uid, 1, False, 500, ctx.now())
    pick(needs, needs.fight_select, ["1"]) if needs.fight_select else needs.sync()
    assert len(needs.remove.every) == 30 and len(needs.remove.options) == 24
    pick(needs, needs.remove, ["page:next"])
    gone = needs.remove.options[0].value
    assert "no longer needs support" in pick(needs, needs.remove, [gone]).text and gone not in ctx.db.support_needs(1, 100)
    assert "page 1 of 3" in hub.text() and len(hub.text()) < 2000 and len(hub.pick.options) == 10
    last = press(press(hub, "▶").response.edits[-1]["view"], "▶").response.edits[-1]["view"]
    assert "page 3 of 3" in last.text() and len(last.pick.options) == 3


def test_the_helper_role_makes_its_holders_helpers_in_the_export(ctx, make_run):
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT)
    role = SimpleNamespace(id=777, mention="<@&777>")
    view = subpage(ctx, "⚙ Helper role")
    done = pick(view, view.role_select, [role])
    assert "<@&777>" in done.text and "cannot read role members" in done.text        # no intent in the tests
    ctx.role_members = lambda guild, rid: [3, 5] if (str(guild), rid) == (str(run["guild_id"]), 777) else None
    assert "2 member(s)" in view.text()
    assert "UWU (role)" in open_panel(ctx)[1].text()
    holders = handlers.role_helper_ids(ctx, run)
    assert holders == {"3", "5"}
    data = exported(ctx, run, holders)
    assert data["3"]["helper"] and data["5"]["helper"] and not data["1"]["helper"]
    assert fingerprint({"p": list(exported(ctx, run))}) is not None
    assert "cleared" in press(view, "Clear helper role").text
    assert handlers.role_helper_ids(ctx, run) == set() and view.clear_role_button.disabled


def test_the_role_is_per_fight_and_per_server(ctx, make_run):
    run = make_run(status="closed")
    ctx.db.set_helper_role(1, run["guild_id"], 777, 500, ctx.now())
    ctx.role_members = lambda g, r: [3]
    assert ctx.db.helper_role(1, run["guild_id"]) == 777 and ctx.db.helper_role(1, 12345) is None
    assert handlers.role_helper_ids(ctx, run) == {"3"}
    other = dict(run); other["guild_id"] = 12345
    assert handlers.role_helper_ids(ctx, other) == set()


def test_flagging_a_player_who_needs_support(ctx, make_run):
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT)
    before = build_signups(ctx.db, run, ctx.cfg)[0]
    view = subpage(ctx, "🆘 Needs support")
    press(view, "➕ Add a player")                                                   # opens the modal
    modal = helper_panel.SupportModal(view)
    modal.who._values, modal.count._values, modal.mode._values = [CY], ["2"], ["soft"]
    it = organizer(user_id=500)
    run_async(modal.on_submit(it))
    assert "2 helper(s)" in it.text and "preferred" in it.text and "<@3> ×2" in it.text
    after = build_signups(ctx.db, run, ctx.cfg)[0]
    assert exported(ctx, run)["3"]["needs_support"] == {"helpers": 2, "required": False}
    assert fingerprint(after) != fingerprint(before)
    modal = helper_panel.SupportModal(view)
    modal.who._values, modal.count._values, modal.mode._values = [CY], ["3"], ["hard"]
    run_async(modal.on_submit(organizer(user_id=500)))
    assert ctx.db.support_needs(1, 100)["3"] == {"helpers": 3, "required": True} and "(required)" in view.text()
    assert "Needs support in UWU:** <@3> ×3 (required)" in press(view, "← Helpers").text
    assert [o.value for o in view.remove.options] == ["3"]
    assert "no longer needs support" in pick(view, view.remove, ["3"]).text
    assert ctx.db.support_needs(1, 100) == {}
    assert "between 1 and 7" in helper_panel.flag(ctx, ctx.db.fight(1), 100, CY, 9, False, 500)


def test_the_panel_belongs_to_the_organizer_who_opened_it(ctx):
    _, view = open_panel(ctx)
    assert run_async(view.interaction_check(organizer(user_id=500))) is True
    other = organizer(user_id=501)
    assert run_async(view.interaction_check(other)) is False and "not yours" in other.text
