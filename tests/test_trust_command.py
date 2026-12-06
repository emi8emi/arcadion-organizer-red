"""/trust: organizers see a player's trust per fight and override the band."""
from conftest import organizer, player, run_async
from test_progscore import member
from bot import trust_handlers


def do(ctx, it, *args):
    run_async(trust_handlers.trust_command(ctx, it, *args))
    return it


def test_players_cannot_use_it(ctx):
    assert "Only organizers" in do(ctx, player(2), member()).text


def test_show_a_new_player(ctx):
    text = do(ctx, organizer(), member()).text
    assert "Ann" in text and "medium" in text and "0 events" in text


def test_override_and_back_to_auto(ctx):
    text = do(ctx, organizer(user_id=500), member(), None, "low").text
    assert "low" in text and ctx.db.trust_overrides(["7"]) == {("7", 1): "low"}
    assert "override: low" in do(ctx, organizer(), member()).text
    text = do(ctx, organizer(), member(), None, "auto").text
    assert ctx.db.trust_overrides(["7"]) == {} and "track record" in text


def test_unknown_fight(ctx):
    assert "No fight called" in do(ctx, organizer(), member(), "nope").text
