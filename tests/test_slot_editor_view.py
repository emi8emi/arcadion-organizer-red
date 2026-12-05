"""The slot editor's text and pickers: readable prog, role emojis, FFLogs marks, and where it starts."""
from bot import slot_editor
from bot.services import checkpoint_name
from conftest import add_player, organizer, run_async
from test_approve import S2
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
    assert f"• <:OT:12> <@2> · {checkpoint_name(cps, 0)} · no character" in text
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
