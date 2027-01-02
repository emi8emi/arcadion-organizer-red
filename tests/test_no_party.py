"""The words for why a player has no party."""
import pytest

from bot.no_party import clean, needs_text, player_text, short_text


def row(code, *roles):
    return {"code": code, "roles": ",".join(roles)}


@pytest.mark.parametrize("r, text, short", [
    (row("signups"), "fewer than 8 players signed up for your slots. More slots = better odds!", "too few signups"),
    (row("roles", "regen", "shield"), "not enough healers at your times.", "not enough healers"),
    (row("roles", "main_tank", "off_tank"), "not enough tanks at your times.", "not enough tanks"),
    (row("roles", "shield", "caster"), "not enough shield healers or casters at your times.",
     "not enough shield healers or casters"),
    (row("prog"), "the others at your times were at a different prog point.", "different prog point"),
    (row("seats", "melee"), "all the melee seats were taken. You'll get priority next time.", "melee seats taken"),
    (row("seats", "melee", "caster"), "all the seats for your roles were taken. You'll get priority next time.",
     "melee/caster seats taken"),
    (row("other"), "we couldn't fit you in at your times.", "didn't fit at their times")])
def test_every_reason(r, text, short):
    assert player_text(r, 8) == f"No party this time: {text}" and short_text(r) == short


@pytest.mark.parametrize("why, out", [(None, ("other", [])), ({"code": "dislikes"}, ("other", [])),
                                      ({"code": "roles"}, ("other", [])), ({"code": "prog", "roles": ["melee"]}, ("prog", [])),
                                      ({"code": "seats", "roles": ["caster", "melee", "x"]}, ("seats", ["melee", "caster"]))])
def test_a_reason_the_bot_does_not_know_is_other(why, out):
    assert clean(why) == out


@pytest.mark.parametrize("roles,text", [
    (["caster"], "a caster"), (["off_tank"], "an off tank"), (["melee", "melee"], "2 melee"),
    (["shield", "main_tank"], "a main tank and a shield healer"), (["caster", "regen", "melee"], "a regen healer, a melee and a caster"),
])
def test_open_seats_in_words(roles, text):
    assert needs_text(roles) == text
