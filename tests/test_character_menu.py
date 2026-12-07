"""The characters menu (panel 🧙 Characters): one private message that updates in place."""
import discord

from bot import character_menu as cm
from bot import characters as ch
from bot import panel
from conftest import player, run_async
from test_characters import FakeLodestone, code, profile, verified


def open_menu(ctx, uid=1):
    it = player(uid, "Ann")
    run_async(panel.press(ctx, it, "chars"))
    sent = it.response.sent[0]
    assert sent["ephemeral"]
    return sent["content"], sent["view"]


def last(it):
    edit = it.response.edits[-1]
    return edit["content"], edit["view"]


def button(view, label):
    return next(c for c in view.children if isinstance(c, discord.ui.Button) and label in (c.label or ""))


def add_via_menu(ctx, view, name="Ann Tank", world="Exodus", uid=1):
    it = player(uid)
    run_async(button(view, "Add").callback(it))
    modal = it.response.modals[0]
    modal.name._value, modal.world._value = name, world
    sub = player(uid)
    run_async(modal.on_submit(sub))
    return sub


def test_an_empty_menu_says_how_to_start_and_verify_is_off(ctx):
    text, view = open_menu(ctx)
    assert "none yet" in text.lower() and "Add character" in text
    assert button(view, "Verify").disabled and not button(view, "Add").disabled
    assert not [c for c in view.children if isinstance(c, discord.ui.Select)]      # nothing to remove


def test_adding_shows_the_code_and_steps_in_the_same_message(ctx):
    ctx.lodestone = FakeLodestone(profile())
    _, view = open_menu(ctx)
    sub = add_via_menu(ctx, view)
    text, view = last(sub)
    assert code(ctx, 1) in text and "Ann Tank @ Exodus" in text and "Character Profile" in text
    assert "<t:" in text                                                            # when the code expires
    assert not button(view, "Verify").disabled
    assert not sub.response.sent and not sub.followup.sent                          # no extra messages


def test_a_bad_name_is_shown_in_the_menu(ctx):
    _, view = open_menu(ctx)
    text, _ = last(add_via_menu(ctx, view, name="Bob"))
    assert "first and last name" in text and ch.get_claim(ctx.db, 1) is None


def test_verify_says_checking_at_once_then_shows_the_result_in_place(ctx, clock):
    ctx.lodestone = FakeLodestone(profile())
    _, view = open_menu(ctx)
    add_via_menu(ctx, view)
    ctx.lodestone = FakeLodestone(profile(intro=code(ctx, 1)))
    it = player(1)
    run_async(button(view, "Verify").callback(it))
    first, final = it.response.edits[0], it.response.edits[-1]
    assert "Checking Lodestone" in first["content"] and all(c.disabled for c in first["view"].children)
    assert "Verified" in final["content"] and "✅ Ann Tank @ Exodus" in final["content"]
    assert "Pending" not in final["content"] and button(final["view"], "Verify").disabled
    assert len(ch.list_characters(ctx.db, 1)) == 1 and not it.followup.sent


def test_a_failed_verify_keeps_the_pending_character_and_explains(ctx):
    ctx.lodestone = FakeLodestone(profile())
    _, view = open_menu(ctx)
    add_via_menu(ctx, view)
    it = player(1)
    run_async(button(view, "Verify").callback(it))                                   # code not in the profile
    text, view = last(it)
    assert "not your code" in text and "Pending" in text and not button(view, "Verify").disabled


def test_remove_asks_then_removes_and_the_list_updates(ctx, clock):
    verified(ctx, clock, 1)
    [c] = ch.list_characters(ctx.db, 1)
    _, view = open_menu(ctx)
    select = next(x for x in view.children if isinstance(x, discord.ui.Select))
    select._values = [str(c["id"])]
    it = player(1)
    run_async(select.callback(it))
    text, view = last(it)
    assert "Remove **Ann Tank @ Exodus**?" in text and ch.list_characters(ctx.db, 1)  # nothing removed yet
    cancel = player(1)
    run_async(button(view, "Cancel").callback(cancel))
    assert ch.list_characters(ctx.db, 1) and "Remove **" not in last(cancel)[0]
    run_async(select.callback(player(1)))
    it = player(1)
    run_async(button(view, "Yes, remove").callback(it))
    text, _ = last(it)
    assert ch.list_characters(ctx.db, 1) == [] and "Removed" in text and "none yet" in text.lower()


def test_add_is_off_at_the_limit(ctx, clock):
    for i in range(ch.MAX_CHARACTERS):
        ctx.db.upsert_player(1, "Ann", now=clock["now"])
        with ctx.db.conn:
            ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) "
                                "VALUES ('1', ?, ?, 'Exodus', 'x')", (str(900 + i), f"Ann Alt{chr(97 + i)}"))
    _, view = open_menu(ctx)
    assert button(view, "Add").disabled


def test_old_panel_character_buttons_open_the_menu(ctx):
    for action in ("add", "verify", "remove", "list"):
        it = player(1)
        run_async(panel.press(ctx, it, action))
        assert isinstance(it.response.sent[0]["view"], cm.CharacterMenu), action


def test_only_the_owner_can_use_it(ctx):
    _, view = open_menu(ctx)
    assert run_async(view.interaction_check(player(2))) is False
    assert run_async(view.interaction_check(player(1))) is True
