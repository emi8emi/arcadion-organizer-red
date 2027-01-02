"""Helpers in parties: who gets enough support, shown in the hub and the slot editor; helper role sync warnings."""
from bot import helper_panel, hub, slot_editor, support
from conftest import organizer, run_async
from test_manual_parties import setup
from test_party_edit import editor


def seat(ctx, pid, did, role, helper=0):
    ctx.db.conn.execute("INSERT INTO party_members (party_id, discord_id, role, is_helper) VALUES (?, ?, ?, ?)",
                        (pid, str(did), role, helper))


def party_with(ctx, slot, who):
    pid = ctx.db.create_manual_party(slot, "500", ctx.now(), 2)
    for did, role, helper in who:
        seat(ctx, pid, did, role, helper)
    return pid


def test_a_player_who_needs_support_is_flagged_until_enough_company_sits_with_them(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    ctx.db.set_support_need(run["fight_id"], 100, "1", 2, True, "9", ctx.now())
    pid = party_with(ctx, slot, [("1", "main_tank", 0), ("3", "melee", 0)])           # 3 has a higher prog: one of two
    [(did, need, have, required)] = support.party_gaps(ctx, run, pid)
    assert (did, need, have, required) == ("1", 2, 1, True)
    assert "Party 1: Player 1 needs 2 helper(s) and has 1 (required)" in support.gap_lines(ctx, run, support.slot_gaps(ctx, run, slot))[0]
    seat(ctx, pid, "2", "regen")                                                # prog 5 > 2: now two
    assert support.party_gaps(ctx, run, pid) == []


def test_a_seated_helper_counts_and_is_not_the_one_supported(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    ctx.db.set_support_need(run["fight_id"], 100, "3", 1, False, "9", ctx.now())
    pid = party_with(ctx, slot, [("3", "melee", 0), ("4", "off_tank", 1)])           # same prog, but 4 is a helper
    assert support.party_gaps(ctx, run, pid) == []
    ctx.db.conn.execute("UPDATE party_members SET is_helper = 0 WHERE party_id = ? AND discord_id = '4'", (pid,))
    assert [g[0] for g in support.party_gaps(ctx, run, pid)] == ["3"]          # equal prog is not company


def test_the_editor_and_hub_show_the_gap_and_the_marks(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    ctx.db.set_support_need(run["fight_id"], 100, "1", 2, False, "9", ctx.now())
    party_with(ctx, slot, [("1", "main_tank", 0), ("4", "off_tank", 1)])
    text = editor(ctx, slot).render()
    assert "needs 2 helper(s) and has 1" in text and "🆘2" in text and "⭐" in text
    it = organizer(user_id=500)
    run_async(hub.start(ctx, it, None))
    assert "needs 2 helper(s) and has 1" in it.response.sent[0]["content"]


def test_the_helper_panel_warns_about_granted_helpers_without_the_role(ctx, make_run, clock):
    run, slot, chan = setup(ctx, make_run)
    fight = ctx.db.fight(run["fight_id"])
    ctx.db.grant_helper(fight["id"], 100, "1", "9", ctx.now())
    ctx.db.grant_helper(fight["id"], 100, "2", "9", ctx.now())
    ctx.db.set_helper_role(fight["id"], run["guild_id"], 77, "9", ctx.now())
    ctx.role_members = lambda g, r: ["2", "8"]
    text = helper_panel.role_text(ctx, fight, run["guild_id"])
    assert "Granted but without the role" in text and "<@1>" in text.split("Granted but without the role")[1].splitlines()[0]
    assert "<@2>" not in text.split("Granted but without the role")[1].splitlines()[0]
    assert "1 role holder(s) are not granted by hand" in text
