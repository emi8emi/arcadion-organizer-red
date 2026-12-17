"""/run hub: the per-event organizer panel (overview, who signed up, shortcuts)."""
from bot import hub, slot_editor
from conftest import add_player, organizer, player, run_async
from test_approve import D2, S2
from test_party_edit import two_parties


def open_hub(ctx, user_id=500):
    it = organizer(user_id=user_id)
    run_async(hub.start(ctx, it, None))
    return it, (it.response.sent[0].get("view") if it.response.sent else None)


def press(view, kind, who=None):
    it = who or organizer(user_id=500)
    run_async(next(c for c in view.children if isinstance(c, kind)).callback(it))
    return it


def test_the_overview_lists_slots_roles_and_the_next_step(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank"], 2, [S2])
    add_player(ctx, run, 2, ["regen", "shield"], 5, [S2])
    it, view = open_hub(ctx)
    text = it.response.sent[0]["content"]
    assert run["name"] in text and "5:00 PM ET · 2 ticked" in text and "MT1" in text and "RG1" in text and "short" in text
    assert "➡" in text and view.slot_id is not None


def test_who_signed_up_shows_prog_roles_helpers_and_support(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank", "off_tank"], 2, [S2], name="Alice")
    add_player(ctx, run, 2, ["regen"], 8, [S2], name="Bob")
    add_player(ctx, run, 3, ["melee"], 5, [S2], name="Cy")
    ctx.db.grant_helper(run["fight_id"], 100, "2", "9", ctx.now())
    ctx.db.set_support_need(run["fight_id"], 100, "1", 2, True, "9", ctx.now())
    ctx.db.set_limits(run["id"], "3", ctx.cfg, drop_checkpoints=2)                # Cy (prog 5) plays down to 3
    ctx.db.upsert_player(4, "Dee", now=ctx.now())
    ctx.db.set_day_availability(run["id"], "4", D2, [S2])                         # ticked without roles or prog
    it, view = open_hub(ctx)
    it2 = press(view, hub.PageButton)
    text = it2.response.edits[-1]["content"]
    lines = text.splitlines()
    assert "5 ticked" not in text and "4 ticked" in text
    assert lines[1].startswith("<@2> ") and "⭐ helper" in lines[1]                      # best prog first
    alice = next(x for x in lines if x.startswith("<@1>"))
    assert "MT/OT" in alice and "🆘 needs 2 (required)" in alice
    from bot.services import checkpoint_label
    cps = ctx.db.checkpoints(run["fight_id"])
    from bot.services import checkpoint_name
    assert f"(down to {checkpoint_name(cps, 3)})" in next(x for x in lines if x.startswith("<@3>"))
    assert f"<@2> · {checkpoint_name(cps, 8)} (no drop)" in lines[1]                 # no checkpoint number
    assert "(no drop)" in lines[1] and "(no drop)" in alice
    assert "⚠ no roles" in next(x for x in lines if x.startswith("<@4>")) and "⚠ no prog" in text


def test_the_role_holders_count_as_helpers_in_the_list(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["regen"], 8, [S2], name="Bob")
    ctx.db.set_helper_role(run["fight_id"], run["guild_id"], 77, "9", ctx.now())
    ctx.role_members = lambda g, r: ["1"] if str(r) == "77" else []
    it, view = open_hub(ctx)
    text = press(view, hub.PageButton).response.edits[-1]["content"]
    assert "<@1>" in text and "⭐ helper" in text


def test_the_shortcuts_open_the_other_panels(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    it, view = open_hub(ctx)
    assert "2 approved" in it.response.sent[0]["content"] and "Parties are approved" in it.response.sent[0]["content"]
    edit = press(view, hub.EditPartiesButton)
    assert isinstance(edit.response.sent[0]["view"], slot_editor.SlotEditView)
    assert press(view, hub.DashboardButton).response.sent
    assert press(view, hub.HelpersButton).response.sent
    assert press(view, hub.EditEventButton).response.sent


def test_the_hub_is_for_its_organizer_and_survives_a_deleted_event(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["regen"], 8, [S2])
    it, view = open_hub(ctx)
    other = organizer(user_id=501)
    assert not run_async(view.interaction_check(other)) and "belongs to the organizer" in other.text
    ctx.db.conn.execute("DELETE FROM runs WHERE id = ?", (run["id"],))
    gone = organizer(user_id=500)
    assert not run_async(view.interaction_check(gone)) and "no longer exists" in gone.text
    nope = player(1)
    run_async(hub.start(ctx, nope, None))
    assert "Only organizers" in nope.text


def test_the_day_and_slot_pickers_move_the_page(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["regen"], 8, [S2], name="Bob")
    it, view = open_hub(ctx)
    sel = next(c for c in view.children if isinstance(c, hub.SlotSelect))
    other = next(o.value for o in sel.options if o.value != str(view.slot_id))
    sel._values = [other]
    press_it = organizer(user_id=500)
    run_async(sel.callback(press_it))
    assert view.slot_id == int(other)
    page = press(view, hub.PageButton).response.edits[-1]["content"]
    assert "Nobody ticked this slot." in page                                    # the page follows the slot picked
    assert all(len(getattr(c, "options", [])) <= 25 for c in view.children)


def test_the_sign_up_list_marks_what_fflogs_shows(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank"], 2, [S2], name="Alice")                  # FFLogs shows 3: fine
    add_player(ctx, run, 2, ["regen"], 8, [S2], name="Bob")                        # FFLogs shows 5: 3 above
    add_player(ctx, run, 3, ["melee"], 5, [S2], name="Cy")                         # nothing known
    add_player(ctx, run, 4, ["caster"], 5, [S2], name="Dee")                       # check queued
    add_player(ctx, run, 5, ["caster"], 0, [S2], name="Eve")                       # scanned, no logs of this fight
    add_player(ctx, run, 6, ["caster"], 0, [S2], name="Fay")                       # linked, never scanned
    for uid in (1, 2, 4, 5, 6):
        ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) "
                            "VALUES (?, ?, ?, 'Exodus', 'x')", (str(uid), f"L{uid}", f"Char {uid}"))
    ctx.db.conn.commit()
    ctx.db.upsert_progress("L1", run["fight_id"], {"checkpoint_idx": 3}, ctx.now())
    ctx.db.upsert_progress("L2", run["fight_id"], {"checkpoint_idx": 5}, ctx.now())
    ctx.db.save_scan("L5", 900, None, ctx.now())
    dee = ctx.db.conn.execute("SELECT id FROM characters WHERE discord_id = '4'").fetchone()["id"]
    ctx.db.enqueue_prog_job(dee, "register", ctx.now(), ctx.now())
    it, view = open_hub(ctx)
    assert "⏳ 1 FFLogs check(s) queued for this event's players" in it.response.sent[0]["content"]
    lines = press(view, hub.PageButton).response.edits[-1]["content"].splitlines()
    line = lambda who: next(x for x in lines if x.startswith(who))                 # noqa: E731
    assert "✅ FFLogs" in line("<@1>")
    assert "⚠ FFLogs 3 below" in line("<@2>")
    assert line("<@3>").endswith(" · no character")
    assert "⏳ FFLogs check queued" in line("<@4>")
    assert line("<@5>").endswith(" · FFLogs: no logs")
    assert line("<@6>").endswith(" · FFLogs: not checked")


EMOJIS = {"MT": "<:MT:11>", "OT": "<:OT:12>", "REGEN": "<:REGEN:13>", "SHIELD": "<:SHIELD:14>",
          "MELEE": "<:MELEE:15>", "PRANGE": "<:PRANGE:16>", "CASTER": "<:CASTER:17>"}
ALL_ROLES = ["main_tank", "off_tank", "regen", "shield", "melee", "ranged", "caster"]


def test_roles_are_shown_with_the_bots_emojis(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank", "ranged"], 2, [S2], name="Alice")
    add_player(ctx, run, 2, ["caster"], 2, [S2], name="Bob")
    ctx.emojis = {k: v for k, v in EMOJIS.items() if k != "CASTER"}                 # one missing: falls back
    it, view = open_hub(ctx)
    lines = press(view, hub.PageButton).response.edits[-1]["content"].splitlines()
    assert "<:MT:11><:PRANGE:16>" in next(x for x in lines if x.startswith("<@1>"))
    assert " · CS" in next(x for x in lines if x.startswith("<@2>"))


def test_a_long_sign_up_list_with_emojis_moves_into_embeds_and_shows_everyone(ctx, make_run, clock):
    run = make_run(per_day=True)
    for uid in range(1, 31):
        add_player(ctx, run, uid, ALL_ROLES, uid % 20, [S2], name=f"Player {uid}")
    ctx.emojis = dict(EMOJIS)
    it, view = open_hub(ctx)
    edit = press(view, hub.PageButton).response.edits[-1]
    texts = [e.description for e in edit["embeds"]]
    assert len(edit["content"]) <= 2000 and texts and all(len(t) <= 4096 for t in texts)
    assert sum(len(t) for t in texts) <= 6000
    shown = "\n".join([edit["content"], *texts])
    assert all(f"<@{uid}> " in shown for uid in range(1, 31)) and "more" not in shown
    back = press(view, hub.PageButton).response.edits[-1]                          # overview: embeds cleared
    assert back["embeds"] == []


def signups(view):
    """Everything the sign-up page shows (message text and embeds)."""
    content, embeds = view.render()
    return "\n".join([content, *(e.description for e in embeds)])


def test_a_hundred_sign_ups_are_paged_and_every_page_fits(ctx, make_run, clock):
    run = make_run(per_day=True)
    for uid in range(1, 101):
        add_player(ctx, run, uid, ALL_ROLES, uid % 20, [S2], name=f"Player {uid}")
    ctx.emojis = dict(EMOJIS)
    it, view = open_hub(ctx)
    press(view, hub.PageButton)
    seen, pages = set(), 0
    while True:
        content, embeds = view.render()
        assert len(content) <= 2000 and sum(len(e.description) for e in embeds) <= 6000
        text = signups(view)
        assert f"page {pages + 1}/" in content
        seen |= {uid for uid in range(1, 101) if f"<@{uid}> " in text}
        pages += 1
        nxt = next(c for c in view.children if isinstance(c, hub.ListPageButton) and c.step == 1)
        if nxt.disabled:
            break
        run_async(nxt.callback(organizer(user_id=500)))
    assert seen == set(range(1, 101)) and 3 <= pages <= 5
    prev = next(c for c in view.children if isinstance(c, hub.ListPageButton) and c.step == -1)
    run_async(prev.callback(organizer(user_id=500)))
    assert f"page {pages - 1}/{pages}" in view.render()[0]


def test_the_role_filter_narrows_the_list_and_starts_at_page_one(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank"], 2, [S2], name="Alice")
    add_player(ctx, run, 2, ["regen", "caster"], 5, [S2], name="Bob")
    add_player(ctx, run, 3, ["regen"], 1, [S2], name="Cy")
    ctx.emojis = dict(EMOJIS)
    it, view = open_hub(ctx)
    assert not any(isinstance(c, hub.RoleFilterSelect) for c in view.children)    # only on the sign-up page
    press(view, hub.PageButton)
    pick = next(c for c in view.children if isinstance(c, hub.RoleFilterSelect))
    assert [o.value for o in pick.options] == ["all", *ALL_ROLES]
    assert str(pick.options[1].emoji) == "<:MT:11>"
    pick._values = ["regen"]
    run_async(pick.callback(organizer(user_id=500)))
    text = signups(view)
    assert "<@2> " in text and "<@3> " in text and "<@1> " not in text
    assert "3 ticked" in text and "2 can play Regen" in text
    pick = next(c for c in view.children if isinstance(c, hub.RoleFilterSelect))
    assert next(o for o in pick.options if o.value == "regen").default
    pick._values = ["all"]
    run_async(pick.callback(organizer(user_id=500)))
    assert "<@1> " in signups(view)


def test_the_hub_and_status_say_not_open_yet_for_an_event_not_open(ctx, make_run):
    from bot import heatmap
    run = make_run(status="draft")
    text = hub.overview_text(ctx, ctx.db.run(run["id"]), "2026-11-02", hub.slot_rows(ctx, run, "2026-11-02"))
    assert "(not open yet)" in text and "(draft)" not in text
    assert "(not open yet)" in heatmap.render(ctx.db, ctx.db.run(run["id"]), ctx.cfg)[0]


def test_the_hub_shows_et_with_the_organizers_own_time(ctx, make_run, clock):
    run = make_run(per_day=True)
    add_player(ctx, run, 1, ["main_tank"], 2, [S2])
    ctx.db.upsert_player(500, "Org", tz="Asia/Tokyo")
    it, view = open_hub(ctx)
    text = it.response.sent[0]["content"]
    assert "your time is ET +14h" in text
    select = next(c for c in view.children if isinstance(c, hub.SlotSelect))
    assert any(o.label.startswith("5:00 PM ET · yours Tue 7:00 AM · 1 ticked") for o in select.options)
