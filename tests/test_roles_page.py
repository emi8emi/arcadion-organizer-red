"""Roles in /availability: a page of toggle buttons in the same message (no form to submit or cancel by accident)."""
import discord

from bot import handlers
from bot.config import ROLES
from bot.services import split_roles
from bot.views import AvailabilityView, RolesPage
from conftest import player, run_async


def menu(ctx, make_run, uid=5):
    make_run()
    it = player(uid, "Ann")
    run_async(handlers.availability(ctx, it))
    return it.response.sent[0]["view"]


def open_roles(view, uid=5):
    it = player(uid)
    run_async(view.roles_button.callback(it))
    return it, it.response.edits[-1]["view"]


def toggle(page, role, uid=5):
    it = player(uid)
    run_async(next(b for b in page.role_buttons if b.role == role).callback(it))
    return it


def test_the_roles_button_turns_the_menu_into_one_toggle_per_role_and_back(ctx, make_run):
    view = menu(ctx, make_run)
    it, page = open_roles(view)
    assert isinstance(page, RolesPage) and [b.role for b in page.role_buttons] == list(ROLES)
    assert all(b.style == discord.ButtonStyle.secondary for b in page.role_buttons)      # a new player has none
    assert "saved at once" in it.response.edits[-1]["content"]
    back = player(5)
    run_async(page.back.callback(back))
    assert isinstance(back.response.edits[-1]["view"], AvailabilityView)


def test_each_click_saves_at_once_and_the_last_role_stays(ctx, make_run):
    view = menu(ctx, make_run)
    _, page = open_roles(view)
    toggle(page, "regen")
    toggle(page, "melee")
    assert split_roles(ctx.db.get_player("5")["roles"]) == ["regen", "melee"]
    it = toggle(page, "melee")                                                          # off again
    assert split_roles(ctx.db.get_player("5")["roles"]) == ["regen"]
    page = it.response.edits[-1]["view"]
    assert next(b for b in page.role_buttons if b.role == "regen").style == discord.ButtonStyle.success
    it = toggle(page, "regen")                                                          # the only one left
    assert "at least one" in it.response.edits[-1]["content"] and split_roles(ctx.db.get_player("5")["roles"]) == ["regen"]
    back = player(5)
    run_async(page.back.callback(back))
    assert view.roles_button.label == "Roles (1)"


def test_no_role_changes_once_every_day_has_closed(ctx, make_run, clock):
    from datetime import timedelta
    from conftest import NOW
    view = menu(ctx, make_run)
    _, page = open_roles(view)
    clock["now"] = NOW + timedelta(days=10)
    it = toggle(page, "regen")
    assert "closed for every day" in it.text and ctx.db.get_player("5")["roles"] == ""


def test_back_after_the_menu_timed_out_gives_a_working_menu(ctx, make_run):
    view = menu(ctx, make_run)
    _, page = open_roles(view)
    view.day = view.days[1]
    view.stop()                                                     # what the 15-minute timeout does
    back = player(5)
    run_async(page.back.callback(back))
    fresh = back.response.edits[-1]["view"]
    assert isinstance(fresh, AvailabilityView) and fresh is not view and not fresh.is_finished()
    assert fresh.day == view.days[1]                                # still on the day they were looking at


def test_a_toggle_retires_the_page_it_replaced(ctx, make_run):
    view = menu(ctx, make_run)
    _, page = open_roles(view)
    toggle(page, "regen")
    assert page.is_finished()
