"""Looking at a draft in Discord: the screen, the files, approving from a button, and who may."""
import json

import pytest

from bot import draft_view as dv
from bot import handlers
from bot.solver_io import import_draft
from conftest import S2, FakeAttachment, add_party_players, add_player, draft_for_day, organizer, player, run_async

D2, HOST = "2026-11-02", 555
SECRET = "8 of the 9 players said they don't like playing with them"


@pytest.fixture
def draft(ctx, make_run):
    """Monday has a draft party; Iris was left out and 6:30 PM did not fill."""
    run = make_run(per_day=True)
    ids = add_party_players(ctx, run, [S2])
    add_player(ctx, run, 20, ["melee"], 0, [S2], name="Iris")
    d = draft_for_day(ctx, run, D2, S2, ids,
                      unfilled_slots=[{"slot": "2026-11-02T18:30", "reason": "Only 6 signed up; 8 needed."}],
                      unmatched_players=[{"player": "20", "reason": SECRET, "why": {"code": "seats", "roles": ["melee"]}}])
    import_draft(ctx.db, run, d, ctx.cfg, D2, ctx.now())
    ctx.owner_id = HOST
    return run


def press(ctx, run, action, it=None):
    it = it or organizer()
    run_async(dv.press(ctx, it, action, run["id"], D2))
    return it


def test_the_screen_shows_parties_prog_and_who_is_left_out(ctx, draft):
    it = press(ctx, draft, "view")
    text, view = it.followup.sent[0]["content"], it.followup.sent[0]["view"]
    assert it.followup.sent[0]["ephemeral"]
    assert text.startswith("**UWU week 1** · Mon 02 Nov · 1 party\n\n**5:00 PM ET · Party 1** · target P1 ")
    assert text.count("(P1 ") == 8
    assert "**No party:**\n• Iris: melee seats taken" in text
    assert "**Times that didn't fill:**\n• 6:30 PM ET: Only 6 signed up; 8 needed." in text
    assert SECRET not in text and [b.item.label for b in view.children] == ["Approve", "Files"]
    it = organizer()
    run_async(handlers.draft_view(ctx, it))
    assert it.followup.sent[0]["content"] == text


def test_a_long_draft_gets_pages(ctx, draft):
    for i in range(100, 200):
        add_player(ctx, draft, i, ["melee"], 0, [S2], name=f"A rather long display name {i}")
        ctx.db.conn.execute("INSERT INTO draft_no_party (run_id, day, discord_id, code) VALUES (?, ?, ?, 'other')",
                            (draft["id"], D2, str(i)))
    sent = press(ctx, draft, "view").followup.sent[0]
    view = sent["view"]
    assert len(view.texts) > 2 and all(len(t) < 2000 for t in view.texts) and "page 1 of" in sent["content"]
    assert all(any(f"name {i}:" in t for t in view.texts) for i in range(100, 200))
    assert view.back.disabled and not view.next.disabled
    it = organizer()
    run_async(view.next.callback(it))
    assert it.response.edits[0]["content"] == view.texts[1] and not view.back.disabled


def test_the_files_can_be_imported_again_and_keep_dislikes_out(ctx, draft):
    sent = press(ctx, draft, "files").followup.sent[0]
    text, made, signups = (f.fp.read() for f in sent["files"])
    assert [f.filename for f in sent["files"]] == [f"uwu-week-1-2026-11-02-{x}" for x in
                                                      ("draft.txt", "draft.json", "signups.json")]
    assert text.decode() == ("UWU week 1 · Mon 02 Nov · 1 party · 1 without one\n\n5:00 PM ET · Party 1 · target P1 Fresh\n"
                             + "".join(f"  {r:<15}Player {i}  P1 Fresh\n" for i, r in enumerate(
                                 ["Main tank", "Off tank", "Regen healer", "Shield healer", "Melee", "Melee", "Ranged",
                                  "Caster"], 1))
                             + "\nNO PARTY (1)\n  Iris: melee seats taken\n"
                               "\nTIMES THAT DIDN'T FILL\n  6:30 PM ET: Only 6 signed up; 8 needed.\n")
    assert len(json.loads(signups)["players"]) == 9 and SECRET.encode() not in made
    before = dv.pages(ctx, draft, D2)
    it = organizer()
    run_async(handlers.draft_import(ctx, it, FakeAttachment(made), day=D2))
    assert "Draft stored" in it.text and dv.pages(ctx, draft, D2) == before


def test_approve_asks_first(ctx, draft):
    asked = press(ctx, draft, "approve").response.sent[0]
    assert asked["content"].startswith("Approve **UWU week 1** · Mon 02 Nov?") and asked["ephemeral"]
    assert ctx.db.day_party_counts(draft["id"], D2) == (1, 0)
    yes, no = asked["view"].children
    run_async(no.callback(organizer()))
    assert ctx.db.day_party_counts(draft["id"], D2) == (1, 0)
    it = organizer()
    run_async(yes.callback(it))
    assert ctx.db.day_party_counts(draft["id"], D2) == (0, 1) and "Approved 1 parties" in it.text
    for action in ("view", "approve", "files"):
        assert "already approved" in press(ctx, draft, action).text


def test_a_newer_draft_is_not_approved_unseen(ctx, draft):
    yes = press(ctx, draft, "approve").response.sent[0]["view"].children[0]
    import_draft(ctx.db, draft, draft_for_day(ctx, draft, D2, S2, [str(i) for i in range(1, 9)]), ctx.cfg, D2, ctx.now())
    it = organizer()
    run_async(yes.callback(it))
    assert "changed in the meantime" in it.text and ctx.db.day_party_counts(draft["id"], D2) == (1, 0)


def test_who_may_use_it(ctx, draft):
    for action in ("view", "approve", "files"):
        assert press(ctx, draft, action, player(1)).text == dv.NOT_ALLOWED
        assert press(ctx, draft, action, organizer(guild_id=999)).text == dv.NOT_ALLOWED      # another server's
        assert dv.NOT_ALLOWED not in press(ctx, draft, action, player(HOST, guild_id=None)).text      # the host's DMs


def test_the_host_approves_from_a_dm_with_the_servers_own_channel(ctx, draft):
    ctx.db.set_guild_setting(100, "parties_channel_id", 77)
    asked = press(ctx, draft, "approve", player(HOST, guild_id=None)).response.sent[0]
    assert "post 1 party in <#77> and ping the players" in asked["content"]
    it = player(HOST, guild_id=None)
    run_async(asked["view"].children[0].callback(it))
    assert "could not find channel 77" in it.text and ctx.db.day_party_counts(draft["id"], D2) == (0, 1)


def test_no_draft_says_so(ctx, make_run):
    run = make_run(per_day=True)
    for action in ("view", "approve", "files"):
        assert "has no draft right now" in press(ctx, run, action).text
    ctx.owner_id = HOST
    assert "gone" in press(ctx, {"id": 999}, "view", player(HOST)).text


def test_three_organizers_approving_at_once_post_each_party_once(ctx, draft):
    import asyncio
    from test_approve import FakeParties, attach, party_posts
    chan = FakeParties()
    attach(ctx, chan)
    create = chan.create_thread

    async def slowly(*a, **kw):
        await asyncio.sleep(0.01)                        # Discord takes a moment: the others get their turn
        return await create(*a, **kw)
    chan.create_thread = slowly
    asked = [press(ctx, draft, "approve").response.sent[0]["view"] for _ in range(3)]
    its = [organizer(user_id=i) for i in range(1, 4)]

    async def all_at_once():
        await asyncio.gather(*(v.children[0].callback(it) for v, it in zip(asked, its)))
    run_async(all_at_once())
    thread, = chan.threads.values()
    assert len(party_posts(thread)) == 1 and len(thread.sent) == 2       # the party and one confirmation message
    said = sorted("Posted 1 parties" in it.text for it in its)
    assert said == [False, False, True]
    assert sum("already approved" in it.text for it in its) == 2


def test_a_draft_imported_while_discord_answers_is_not_approved_unseen(ctx, draft):
    yes = press(ctx, draft, "approve").response.sent[0]["view"].children[0]
    it = organizer()
    answer = it.response.edit_message

    async def edit_message(**kw):                        # the import lands while the press is being answered
        import_draft(ctx.db, draft, draft_for_day(ctx, draft, D2, S2, [str(i) for i in range(1, 9)]), ctx.cfg, D2,
                     ctx.now())
        await answer(**kw)
    it.response.edit_message = edit_message
    run_async(yes.callback(it))
    assert "changed in the meantime" in it.text and ctx.db.day_party_counts(draft["id"], D2) == (1, 0)


@pytest.fixture
def short(ctx, make_run):
    """Monday has no full party, but seven of eight for 5 PM (no caster) and a player nobody needs."""
    run = make_run(per_day=True)
    ids = add_party_players(ctx, run, [S2])
    ctx.db.conn.execute("DELETE FROM availability WHERE discord_id = '8'")
    add_player(ctx, run, 20, ["melee"], 0, [S2], name="Iris")
    d = draft_for_day(ctx, run, D2, S2, ids)
    (pa,) = d["parties"]
    d.update(parties=[], almost_full=[{**pa, "members": pa["members"][:7], "open_roles": ["caster"]}],
             unmatched_players=[{"player": i, "why": {"code": "roles", "roles": ["caster"]}} for i in [*ids[:7], "20"]])
    import_draft(ctx.db, run, d, ctx.cfg, D2, ctx.now())
    ctx.owner_id = HOST
    return run


def add(ctx, run, it=None, view=None):
    from bot.draft_view import AddSelect
    view = view or press(ctx, run, "view").followup.sent[0]["view"]
    select = next(c for c in view.children if isinstance(c, AddSelect))
    select._values = [o.value for o in select.options]
    it = it or organizer()
    run_async(select.callback(it))
    return it


def test_an_almost_full_party_is_suggested_and_can_be_added(ctx, short):
    sent = press(ctx, short, "view").followup.sent[0]
    assert ("**Almost full, not in the draft yet:**\n**5:00 PM ET** · target P1 Fresh · 7 of 8, needs a caster\n"
            "Main tank: Player 1 (P1 Fresh)") in sent["content"] and "0 parties" in sent["content"]
    assert "Approve" not in [getattr(getattr(c, "item", c), "label", None) for c in sent["view"].children]
    assert "no parties to approve" in press(ctx, short, "approve").text
    edit = add(ctx, short).response.edits[0]
    assert edit["content"].startswith("➕ Added 1 party to the draft.\n**UWU week 1** · Mon 02 Nov · 1 party")
    assert "Party 1** · target P1 Fresh · 7 of 8, needs a caster" in edit["content"]
    assert "Almost full" not in edit["content"] and edit["content"].count("• ") == 1          # only Iris is left out
    assert [b.item.label for b in edit["view"].children] == ["Approve", "Files"]
    assert ctx.db.day_party_counts(short["id"], D2) == (1, 0)


def test_two_organizers_adding_the_same_one_add_it_once(ctx, short):
    views = [press(ctx, short, "view").followup.sent[0]["view"] for _ in range(2)]
    add(ctx, short, view=views[0])
    assert "already added" in add(ctx, short, view=views[1]).text
    assert ctx.db.day_party_counts(short["id"], D2) == (1, 0)


def test_only_organizers_add(ctx, short):
    view = press(ctx, short, "view").followup.sent[0]["view"]
    assert add(ctx, short, player(1), view).text == dv.NOT_ALLOWED and len(ctx.db.almost_full(short["id"], D2)) == 1


def test_the_thread_says_which_seat_is_open(ctx, short):
    from test_approve import FakeParties, attach
    chan = FakeParties()
    attach(ctx, chan)
    add(ctx, short)
    it = organizer()
    run_async(press(ctx, short, "approve").response.sent[0]["view"].children[0].callback(it))
    thread, = chan.threads.values()
    assert "⚠ Short by 1: still needs a caster" in "\n".join(m["content"] for m in thread.sent)


def test_almost_full_parties_survive_the_files_and_an_import(ctx, short):
    def round_trip():
        text, made, _ = (f.fp.read().decode() for f in press(ctx, short, "files").followup.sent[0]["files"])
        it = organizer()
        run_async(handlers.draft_import(ctx, it, FakeAttachment(made.encode()), day=D2))
        assert "1 almost full: add them with /draft view." in it.text
        assert ctx.db.day_party_counts(short["id"], D2) == (0, 0) and len(ctx.db.almost_full(short["id"], D2)) == 1
        return text
    assert "ALMOST FULL, NOT IN THE DRAFT YET (1)\n\n5:00 PM ET · target P1 Fresh · 7 of 8, needs a caster" in round_trip()
    add(ctx, short)
    assert "5:00 PM ET · Party 1 · target P1 Fresh · 7 of 8, needs a caster" in round_trip()


@pytest.mark.parametrize("change,says", [
    (lambda pa: pa.update(open_roles=[]), "roles do not match"),
    (lambda pa: pa.update(open_roles=["melee"]), "roles do not match"),
    (lambda pa: pa["members"][0].update(player="404"), "not in the current signups"),
])
def test_a_broken_suggestion_is_refused(ctx, short, change, says):
    made = json.loads(press(ctx, short, "files").followup.sent[0]["files"][1].fp.read())
    change(made["almost_full"][0])
    it = organizer()
    run_async(handlers.draft_import(ctx, it, FakeAttachment(json.dumps(made).encode()), day=D2))
    assert "Draft refused" in it.text and says in it.text


def test_unticking_every_almost_full_party_does_nothing(ctx, short):
    run = short
    day = ctx.db.conn.execute("SELECT day FROM draft_almost_full LIMIT 1").fetchone()["day"]
    view = dv.DraftPages(ctx, run, day)
    select = next(c for c in view.children if isinstance(c, dv.AddSelect))
    select._values = []
    it = organizer(user_id=500)
    run_async(select.callback(it))
    assert it.response.edits == [] and ctx.db.almost_full(run["id"], day)
