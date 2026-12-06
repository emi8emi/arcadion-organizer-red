"""The slot editor's text and pickers: readable prog, role emojis, FFLogs marks, and where it starts."""
from bot import slot_editor
from bot.services import checkpoint_name
from conftest import add_player, organizer, run_async
from test_approve import D2, S2
from test_hub import EMOJIS
from test_party_edit import two_parties


def open_editor(ctx, slot):
    it = organizer(user_id=500)
    run_async(slot_editor.open_slot_panel(ctx, it, slot))
    return it.response.sent[0]["view"]


def setup(ctx, make_run):
    run, slot, pids, thread, chan = two_parties(ctx, make_run)
    for uid in (20, 21):
        add_player(ctx, run, uid, ["regen", "caster"] if uid == 20 else ["melee"], 5, [S2], name=f"Standby {uid}")
    ctx.emojis = dict(EMOJIS)
    return run, slot, pids


def test_parties_show_prog_names_role_emojis_and_fflogs(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    cps = ctx.db.checkpoints(run["fight_id"])
    ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) "
                        "VALUES ('1', 'L1', 'Ann', 'Exodus', 'x')")
    ctx.db.conn.commit()
    ctx.db.upsert_progress("L1", run["fight_id"], {"checkpoint_idx": 4}, ctx.now())
    view = open_editor(ctx, slot)
    text = view.render()
    assert f"**Party 1** · {checkpoint_name(cps, 0)}" in text and "0: " not in text
    assert f"• <:MT:11> <@1> · {checkpoint_name(cps, 0)} · ✅ FFLogs" in text
    assert f"• <:OT:12> <@2> · {checkpoint_name(cps, 0)}\n" in text                   # no per-line "no character"
    standby = next(x for x in text.splitlines() if x.startswith("Standby"))
    assert f"<@20> {checkpoint_name(cps, 5)} <:REGEN:13><:CASTER:17>" in standby and "<@21>" in standby


def test_full_parties_open_on_swap_and_a_short_one_on_add(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    assert open_editor(ctx, slot).action == "swap"
    ctx.db.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = '3'", (pids[0],))
    ctx.db.conn.commit()
    assert open_editor(ctx, slot).action == "add"


def test_pickers_carry_role_emojis_and_prog_and_swap_offers_who_can_play_the_seat_first(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    cps = ctx.db.checkpoints(run["fight_id"])
    view = open_editor(ctx, slot)
    first = view.subject_select.options[0]
    assert str(first.emoji) == "<:MT:11>" and checkpoint_name(cps, 0) in first.description
    view.subject = "3"                                                    # Party 1's regen healer
    view.refresh()
    opts = [o for o in view.object_select.options if o.value not in ("-", slot_editor.ANYONE)]
    assert [o.value for o in opts][:2] == ["20", "21"]
    assert "can play Regen" in opts[0].description and "can play" not in opts[1].description
    assert "RG/CS" in opts[0].description


def test_the_reminder_about_reasons_only_shows_when_someone_is_taken_out(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    view = open_editor(ctx, slot)
    assert "keep it polite" in view.render()
    view.action = "move"
    view.refresh()
    assert "keep it polite" not in view.render()


def test_a_long_editor_text_moves_into_embeds(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    view = open_editor(ctx, slot)
    view.notice = "\n".join(f"note line {i} " + "x" * 80 for i in range(30))   # ~2,700 characters
    content, embeds = view.render_parts()
    assert len(content) <= 2000 and embeds and "note line 29" in embeds[-1].description


def short_party(ctx, pid, *ids):
    """Take players out of a party and off the slot (they left), so they are not on standby either."""
    run_id = ctx.db.party(pid)["run_id"]
    for d in ids:
        ctx.db.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = ?", (pid, d))
        ctx.db.set_day_availability(run_id, d, D2, [])
    ctx.db.conn.commit()


def test_members_without_a_character_are_summed_up_once(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    text = open_editor(ctx, slot).render()
    assert "no character" not in "\n".join(x for x in text.splitlines() if x.startswith("•"))
    assert "16 members have no verified character" in text


def test_the_picker_flags_problems_and_lists_clean_candidates_first(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    add_player(ctx, run, 22, ["regen"], 9, [S2], name="High")                  # clean, can play regen
    ctx.db.conn.execute("UPDATE parties SET target_idx = 4 WHERE id = ?", (pids[0],))
    ctx.db.conn.execute("UPDATE players SET prog_index = 2 WHERE discord_id = '20'")   # below the target now
    ctx.db.conn.commit()
    view = open_editor(ctx, slot)
    view.subject = "3"                                                          # party 1's regen healer
    view.refresh()
    opts = [o for o in view.object_select.options if o.value not in ("-", slot_editor.ANYONE)]
    assert [o.value for o in opts][:2] == ["22", "20"]                          # both can play regen; clean first
    assert "⚠ below target" in opts[1].description and "⚠" not in opts[0].description


def test_fill_from_standby_stages_one_player_per_open_seat(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)                                      # standby: 20 regen/caster, 21 melee
    add_player(ctx, run, 22, ["regen"], 0, [S2], name="Close")                  # prog nearest the target (0)
    short_party(ctx, pids[0], "3", "5")                                         # party 1 needs a regen and a melee
    view = open_editor(ctx, slot)
    assert view.action == "add"
    fill = next(c for c in view.children if isinstance(c, slot_editor.FillButton))
    it = organizer(user_id=500)
    run_async(fill.callback(it))
    adds = sorted((op["player"], op["role"]) for op in view.ops)
    assert adds == [("21", "melee"), ("22", "regen")]
    assert not view.preview().errors and "Staged 2" in view.render()
    assert ctx.db.party_members(pids[0]) and len(ctx.db.party_members(pids[0])) == 6   # nothing applied yet


def test_fill_from_standby_says_when_nobody_fits(ctx, make_run, clock):
    run, slot, pids = setup(ctx, make_run)
    short_party(ctx, pids[0], "1")                                              # needs a main tank: nobody on standby
    view = open_editor(ctx, slot)
    run_async(next(c for c in view.children if isinstance(c, slot_editor.FillButton)).callback(organizer(user_id=500)))
    assert view.ops == [] and "Main tank" in view.render() and "nobody on standby" in view.render()


def busy_slot(ctx, make_run):
    """Two parties (party 1 short by 4) and 60 players on standby: what a real slot looks like."""
    run, slot, pids, thread, chan = two_parties(ctx, make_run)
    roles = [["regen"], ["melee"], ["main_tank", "off_tank"], ["caster", "ranged"], ["shield", "regen"]]
    for uid in range(100, 160):
        add_player(ctx, run, uid, roles[uid % 5], uid % 15, [S2], name=f"Standby {uid}")
    short_party(ctx, pids[0], "1", "3", "5", "8")
    return slot, pids


def count_queries(ctx):
    calls = {"n": 0}
    real = ctx.db.conn.execute

    def counted(*a, **k):
        calls["n"] += 1
        return real(*a, **k)
    ctx.db.conn.execute = counted
    return calls


def test_a_busy_slot_stays_within_a_query_budget(ctx, make_run, clock):
    """Every click must answer Discord within 3 s, over a network database too: keep the queries per click low."""
    slot, pids = busy_slot(ctx, make_run)
    calls = count_queries(ctx)
    it = organizer(user_id=500)
    run_async(slot_editor.open_slot_panel(ctx, it, slot))
    assert calls["n"] <= 120, f"opening the editor: {calls['n']} queries"
    view = it.response.sent[0]["view"]
    calls["n"] = 0
    pick = view.subject_select
    pick._values = [str(pids[0])]
    run_async(pick.callback(organizer(user_id=500)))
    assert calls["n"] <= 120, f"picking a party: {calls['n']} queries"
    calls["n"] = 0
    run_async(next(c for c in view.children if isinstance(c, slot_editor.FillButton)).callback(organizer(user_id=500)))
    assert len(view.ops) == 4 and calls["n"] <= 250, f"fill: {calls['n']} queries"


def test_fill_answers_discord_before_the_work(ctx, make_run, clock):
    slot, pids = busy_slot(ctx, make_run)
    view = open_editor(ctx, slot)
    it = organizer(user_id=500)
    order = []
    real_defer = it.response.defer

    async def defer(**kw):
        order.append(("defer", len(view.ops)))
        await real_defer(**kw)
    it.response.defer = defer
    run_async(next(c for c in view.children if isinstance(c, slot_editor.FillButton)).callback(it))
    assert order == [("defer", 0)] and "Staged 4" in it.response.edits[-1]["content"] + "".join(
        e.description for e in it.response.edits[-1].get("embeds", []))
