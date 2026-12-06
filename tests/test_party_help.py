"""Ask for help from a party's thread: flag, ping, dashboard and hub lines, and clearing it."""
from bot import dashboard, hub, party_views
from conftest import organizer, player, run_async
from test_party_edit import two_parties


def press(ctx, party_id, who):
    run_async(party_views.press_help(ctx, who, party_id))
    return who


def submit(ctx, party_id, who, note):
    modal = party_views.HelpModal(ctx, party_id)
    modal.note._value = note
    run_async(modal.on_submit(who))
    return who


def test_a_member_asks_for_help_and_it_shows_everywhere(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    pid = parties[0]
    member = ctx.db.party_members(pid)[0]["discord_id"]
    it = press(ctx, pid, player(int(member)))
    assert it.response.modals and "Request help" in it.response.modals[0].title          # a note is asked for
    thread.sent.clear()
    submit(ctx, pid, player(int(member)), "need a healer who knows the fight")
    row = ctx.db.party(pid)
    assert row["help_by"] == member and row["help_note"] == "need a healer who knows the fight"
    assert any("Help requested" in (e.get("content") or "") for e in thread.edits)         # the party message got the flag
    assert any("asks for help" in (m.get("content") or "") for m in thread.sent)
    rows = run_async(dashboard.collect(ctx, run, "2026-11-02"))
    assert any("🚩 Help requested" in text for r in rows if r["party"]["id"] == pid for _, text in r["issues"])
    it = organizer(user_id=500)
    run_async(hub.start(ctx, it, None))
    assert "🚩" in it.response.sent[0]["content"] and "need a healer" in it.response.sent[0]["content"]


def test_pressing_again_clears_the_flag_and_outsiders_cannot_ask(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    pid = parties[0]
    member = int(ctx.db.party_members(pid)[0]["discord_id"])
    ctx.db.set_party_help(pid, str(member), "", ctx.now())
    it = press(ctx, pid, organizer(user_id=500))
    assert ctx.db.party(pid)["help_requested_utc"] is None and "Marked as helped" in it.text
    stranger = press(ctx, pid, player(999))
    assert "Only the players in this party" in stranger.text and not stranger.response.modals
    assert ctx.db.party(pid)["help_requested_utc"] is None


def test_the_button_label_follows_the_flag(ctx, make_run, clock):
    asked = party_views.PartyActionsView(1, True)
    fresh = party_views.PartyActionsView(1)
    assert [c.item.label if hasattr(c, "item") else c.label for c in asked.children][1] == "✅ Help received"
    assert [c.item.label if hasattr(c, "item") else c.label for c in fresh.children][1] == "🚩 Request help"


# ---------------------------------------------------------------- organizers are told in the reminder channel

def organizers_channel(ctx, run, chan):
    from test_approve import PARTIES_CHANNEL
    ctx.db.set_guild_setting(run["guild_id"], "reminder_channel_id", PARTIES_CHANNEL)
    ctx.db.set_guild_setting(run["guild_id"], "organizer_role_id", 777)
    chan.sent = []


def submit_with(ctx, party_id, who, note, private):
    modal = party_views.HelpModal(ctx, party_id)
    modal.note._value = note
    modal.who._values = ["private" if private else "public"]
    run_async(modal.on_submit(who))
    return who


def test_a_help_request_tells_the_organizers_in_their_channel_with_the_thread_link(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    pid = parties[0]
    organizers_channel(ctx, run, chan)
    member = int(ctx.db.party_members(pid)[0]["discord_id"])
    thread.sent.clear()
    submit_with(ctx, pid, player(member), "our healer left", private=False)
    [alert] = chan.sent
    assert "<@&777>" in alert["content"] and "our healer left" in alert["content"]
    assert f"/{ctx.db.party(pid)['thread_id']}" in alert["content"]                       # a link to the party's thread
    said = [m.get("content") or "" for m in thread.sent]
    assert any("asks for help" in t for t in said) and not any("<@&777>" in t for t in said)   # no organizer ping there
    assert ctx.db.party(pid)["help_requested_utc"]                                          # the party sees the flag


def test_a_private_help_request_reaches_only_the_organizers(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    pid = parties[0]
    organizers_channel(ctx, run, chan)
    member = int(ctx.db.party_members(pid)[0]["discord_id"])
    thread.sent.clear()
    edits = len(thread.edits)
    it = submit_with(ctx, pid, player(member), "someone is being rude", private=True)
    [alert] = chan.sent
    assert "private" in alert["content"].lower() and "someone is being rude" in alert["content"]
    assert thread.sent == [] and len(thread.edits) == edits                              # nothing in the thread
    assert ctx.db.party(pid)["help_requested_utc"] is None
    assert "organizers only" in it.text.lower()


def test_the_public_option_is_the_default(ctx, make_run, clock):
    modal = party_views.HelpModal(ctx, 1)
    assert [o.value for o in modal.who.options if o.default] == ["public"]


def test_the_help_reply_only_says_the_organizers_were_told_when_they_were(ctx, make_run, clock):
    run, slot, parties, thread, chan = two_parties(ctx, make_run)
    pid = parties[0]
    member = int(ctx.db.party_members(pid)[0]["discord_id"])
    it = submit_with(ctx, pid, player(member), "", private=False)          # no reminder channel, no organizer role
    assert "organizers have been told" not in it.text.lower() and "thread" in it.text.lower()
    organizers_channel(ctx, run, chan)
    ctx.db.clear_party_help(pid)
    it = submit_with(ctx, pid, player(member), "", private=False)
    assert "organizers have been told" in it.text.lower()
