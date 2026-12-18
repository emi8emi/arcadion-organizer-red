"""🧾 PF player: a party member names the character in a Party Finder seat (checked on the Lodestone)."""
import pytest

from bot import party_views
from bot.lodestone import LodestoneError, Profile
from conftest import NOW, organizer, player, run_async
from test_characters import FakeLodestone
from test_votes import two_parties


def reply(it):
    msgs = it.response.sent + it.followup.sent
    return msgs[-1]["content"]


@pytest.fixture
def said(monkeypatch):
    lines = []

    async def say(ctx, party_id, text, mentions=None):
        lines.append(text)
    monkeypatch.setattr(party_views, "say_in_thread", say)

    async def refresh(ctx, party_id):
        return ""
    monkeypatch.setattr(party_views, "refresh_party_message", refresh)
    return lines


def with_seat(ctx, make_run):
    run, pa, _ = two_parties(ctx, make_run)
    ctx.db.conn.execute("INSERT INTO party_pf (party_id, role, name, added_utc, added_by) VALUES (?, 'ranged', NULL, 'x', '500')",
                        (pa,))
    ctx.db.conn.commit()
    ctx.lodestone = FakeLodestone(Profile("4242", "Lord Farquaad", "Duloc", ""))
    return pa, ctx.db.party_pf(pa)[0]["id"]


def test_a_member_names_the_pf_player(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad @ duloc"))
    row = ctx.db.party_pf(pa)[0]
    assert (row["char_name"], row["char_world"], row["lodestone_id"], row["char_by"]) == ("Lord Farquaad", "Duloc", "4242", "2")
    assert said == ["🧾 <@2> set the PF ranged to Lord Farquaad@Duloc."]
    assert "Saved" in reply(it)


def test_a_name_the_lodestone_doesnt_know_is_refused(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaadl@Exodus"))
    assert reply(it) == ("I couldn't find Lord Farquaadl on Exodus on the Lodestone. Check the spelling and the world.")
    assert ctx.db.party_pf(pa)[0]["char_name"] is None and said == []


def test_a_badly_typed_name_is_explained(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "LordFarquaad"))
    assert reply(it) == "Type it as Name Surname@World, like Lord Farquaad@Duloc."
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "LordFarquaad@Duloc"))
    assert reply(it) == "A character name is a first and last name, like Y'shtola Rhul."


def test_the_lodestone_being_down_is_said(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    ctx.lodestone = FakeLodestone(error=LodestoneError("down"))
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad@Duloc"))
    assert reply(it) == "I couldn't reach the Lodestone right now. Try again in a bit."


def test_someone_outside_the_party_cant(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    it = player(9)                                                        # in the other party
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad@Duloc"))
    assert reply(it) == "Only this party's players (or organizers) can do this."
    it = organizer(user_id=500)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad@Duloc"))
    assert ctx.db.party_pf(pa)[0]["char_by"] == "500"


def test_a_party_without_pf_seats_says_to_ask_an_organizer(ctx, make_run, said):
    run, pa, _ = two_parties(ctx, make_run)
    it = player(2)
    run_async(party_views.open_pf_modal(ctx, it, pa))
    assert reply(it) == ("This party has no Party Finder seats. Ask an organizer to add one first "
                         "(🚩 Request help).")


def test_the_button_shows_only_with_pf_seats(ctx, make_run):
    pa, _ = with_seat(ctx, make_run)
    party = ctx.db.party(pa)
    ids = lambda view: [c.item.custom_id for c in view.children]                     # noqa: E731
    assert f"ppf:{pa}" in ids(party_views.PartyActionsView.of(party, pf=True))
    assert f"ppf:{pa}" not in ids(party_views.PartyActionsView.of(party))
    it = player(2)
    run_async(party_views.open_pf_modal(ctx, it, pa))
    assert it.response.modals                                                         # the seat + name form


def owned(ctx, uid, lodestone_id="4242", name="Lord Farquaad"):
    ctx.db.upsert_player(uid, "P", now=NOW)
    ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) "
                        "VALUES (?, ?, ?, 'Exodus', 'x')", (str(uid), lodestone_id, name))
    ctx.db.conn.commit()


def test_a_party_members_own_character_is_refused(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    owned(ctx, 3)                                                         # player 3 is in this party
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad@Duloc"))
    assert reply(it) == "Lord Farquaad@Duloc is <@3>'s character, and they're already in this party."
    assert ctx.db.party_pf(pa)[0]["char_name"] is None and said == []


def test_a_character_on_another_pf_seat_is_refused(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    ctx.db.add_pf_seat(pa, "caster", 500, NOW)
    other = ctx.db.party_pf(pa)[1]["id"]
    run_async(party_views.set_pf_character(ctx, player(2), pa, seat, "Lord Farquaad@Duloc"))
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, other, "Lord Farquaad@Duloc"))
    assert reply(it) == "Lord Farquaad@Duloc is already in this party (PF ranged)."
    assert ctx.db.party_pf(pa)[1]["char_name"] is None
    it = player(2)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "Lord Farquaad@Duloc"))     # the same seat again is fine
    assert "Saved" in reply(it)


def test_an_empty_name_clears_the_seat(ctx, make_run, said):
    pa, seat = with_seat(ctx, make_run)
    run_async(party_views.set_pf_character(ctx, player(2), pa, seat, "Lord Farquaad@Duloc"))
    it = player(4)
    run_async(party_views.set_pf_character(ctx, it, pa, seat, "  "))
    row = ctx.db.party_pf(pa)[0]
    assert (row["char_name"], row["char_world"], row["lodestone_id"]) == (None, None, None)
    assert reply(it) == "🧾 Cleared the PF ranged."
    assert said[-1] == "🧾 <@4> cleared the PF ranged."
