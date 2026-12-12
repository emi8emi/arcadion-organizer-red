"""Discord actions that failed for a missing permission are stored and retried (migration 0021, bot/retries.py)."""
from datetime import timedelta
from types import SimpleNamespace

import discord

from bot import handlers, retries
from conftest import organizer, run_async

G = "100"
REMIND, PARTIES, OTHER = 1, 2, 3


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")


def not_found():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")


class Chan:
    """A channel or thread: `blocked` makes every call fail like a missing permission."""

    def __init__(self, id, parent_id=None):
        self.id, self.parent_id, self.sent, self.blocked, self.deleted = id, parent_id, [], False, False
        self.added, self.removed = [], []

    async def send(self, content=None, **kw):
        if self.blocked:
            raise forbidden()
        self.sent.append(content)
        return SimpleNamespace(id=500 + len(self.sent))

    async def delete(self):
        if self.blocked:
            raise forbidden()
        self.deleted = True

    async def add_user(self, user):
        if self.blocked:
            raise forbidden()
        self.added.append(str(user.id))

    async def remove_user(self, user):
        if self.blocked:
            raise forbidden()
        self.removed.append(str(user.id))


class Server:
    def __init__(self, *ids):
        self.chans = {i: Chan(i) for i in ids}

    async def get(self, cid):
        c = self.chans.get(int(cid))
        if c is None:
            raise not_found()
        return c


def server(ctx):
    s = Server(REMIND, PARTIES, OTHER)
    ctx.get_channel = s.get
    ctx.db.set_guild_setting(G, "reminder_channel_id", REMIND)
    return s


def add(ctx, key, what="do a thing", guild=G, channel=PARTIES, payload=None):
    return run_async(retries.add(ctx, "test", key, guild_id=guild, channel_id=channel, what=what,
                                 payload=payload or {"k": key}, error=forbidden()))


def test_a_missing_permission_is_stored_once_and_told_once_per_channel(ctx, clock):
    s = server(ctx)
    assert add(ctx, 1, "post the parties")
    assert not add(ctx, 1, "post the parties")                    # the same action again: counted, not stored twice
    assert add(ctx, 2, "post the rate button")                    # another action in that channel: no second notice
    assert [(r["key"], r["attempts"]) for r in ctx.db.retries_of(G)] == [("1", 2), ("2", 1)]
    assert len(s.chans[REMIND].sent) == 1
    text = s.chans[REMIND].sent[0]
    assert f"<#{PARTIES}>" in text and "post the parties" in text and "/settings retry" in text
    add(ctx, 3, channel=OTHER)                                    # another channel: its own notice
    assert len(s.chans[REMIND].sent) == 2


def test_lists_in_the_payload_are_merged(ctx, clock):
    server(ctx)
    add(ctx, 1, payload={"remove": ["1"], "thread_id": "9"})
    add(ctx, 1, payload={"remove": ["2", "1"], "thread_id": "9"})
    assert retries.payload_of(ctx.db.retries_of(G)[0]) == {"remove": ["1", "2"], "thread_id": "9"}


def test_new_work_merged_into_a_stored_action_restarts_its_week(ctx, clock):
    """A failure merged in on day 6 (more members to add) must not be dropped on day 7 with the first one."""
    server(ctx)
    add(ctx, 1, payload={"add": ["1"]})
    first = ctx.db.retries_of(G)[0]["created_utc"]
    clock["now"] += timedelta(days=6)
    add(ctx, 1, payload={"add": ["2"]})                       # new work
    renewed = ctx.db.retries_of(G)[0]["created_utc"]
    assert renewed > first
    clock["now"] += timedelta(minutes=10)
    add(ctx, 1, payload={"add": ["2"]})                       # the same work failing again: its age stays
    assert ctx.db.retries_of(G)[0]["created_utc"] == renewed


def test_due_actions_run_after_the_wait_and_success_is_told(ctx, clock, monkeypatch):
    s = server(ctx)
    calls = []

    async def ok(ctx, payload):
        calls.append(payload)
        return True
    monkeypatch.setitem(retries.RUNNERS, "test", ok)
    add(ctx, 1, "post the parties")
    assert run_async(retries.run_due(ctx)) == ([], []) and calls == []
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == (["post the parties"], [])
    assert calls == [{"k": 1}] and ctx.db.retries_of(G) == []
    assert "works again" in s.chans[REMIND].sent[-1] and f"<#{PARTIES}>" in s.chans[REMIND].sent[-1]


def test_still_forbidden_waits_again_and_gone_or_old_ones_are_dropped(ctx, clock, monkeypatch):
    s = server(ctx)

    async def runner(ctx, payload):
        if payload["k"] == "blocked":
            raise forbidden()
        raise not_found()
    monkeypatch.setitem(retries.RUNNERS, "test", runner)
    add(ctx, "blocked", "post the parties")
    add(ctx, "gone", "delete a thread")
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([], ["post the parties"])
    assert [(r["key"], r["attempts"]) for r in ctx.db.retries_of(G)] == [("blocked", 2)]
    assert run_async(retries.run_due(ctx)) == ([], [])             # not due again for 10 minutes
    clock["now"] += timedelta(days=8)
    assert run_async(retries.run_due(ctx)) == ([], [])             # given up after retry_days
    assert ctx.db.retries_of(G) == [] and len(s.chans[REMIND].sent) == 1   # and no "works again"


def test_settings_retry_runs_this_servers_actions_now(ctx, clock, monkeypatch):
    server(ctx)
    blocked = {"yes": True}

    async def runner(ctx, payload):
        if blocked["yes"]:
            raise forbidden()
        return True
    monkeypatch.setitem(retries.RUNNERS, "test", runner)
    it = organizer()
    run_async(handlers.settings_retry(ctx, it))
    assert "nothing is waiting" in it.text.lower()
    add(ctx, 1, "post the parties")
    add(ctx, 2, "post elsewhere", guild="999")
    it = organizer()
    run_async(handlers.settings_retry(ctx, it))                    # right away, no 10 minute wait
    assert "still" in it.text.lower() and "post the parties" in it.text and "elsewhere" not in it.text
    blocked["yes"] = False
    it = organizer()
    run_async(handlers.settings_retry(ctx, it))
    assert "post the parties" in it.text and "still" not in it.text.lower()
    assert ctx.db.retries_of(G) == [] and len(ctx.db.retries_of("999")) == 1


def test_settings_show_counts_what_is_waiting(ctx, clock):
    server(ctx)
    add(ctx, 1)
    it = organizer()
    run_async(handlers.settings_show(ctx, it))
    assert "waiting on a permission" in it.text.lower() and "/settings retry" in it.text


# ---------------------------------------------------------------- where the failures come from

def blockable(obj, name):
    """Make obj.<name> fail like a missing permission while the returned switch says so."""
    real, state = getattr(obj, name), {"blocked": True}

    async def call(*a, **kw):
        if state["blocked"]:
            raise forbidden()
        return await real(*a, **kw)
    setattr(obj, name, call)
    return state


def test_parties_refused_at_approval_are_posted_once_the_permission_is_there(ctx, make_run, clock):
    from test_approve import PARTIES_CHANNEL, FakeParties, approve, attach, party_posts, setup_day
    run, ids = setup_day(ctx, make_run)
    chan = FakeParties()
    attach(ctx, chan)
    gate = blockable(chan, "create_thread")
    it = approve(ctx)
    assert "Posted 0 parties" in it.text and "by myself" in it.text
    [row] = ctx.db.retries_of(100)
    assert row["kind"] == "post_day" and row["channel_id"] == str(PARTIES_CHANNEL)
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx))[1] == [row["what"]]          # still refused: waits again
    gate["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    done, failing = run_async(retries.run_due(ctx))
    assert done == [row["what"]] and failing == [] and ctx.db.retries_of(100) == []
    assert len(chan.threads) == 1 and len(party_posts(chan.threads[7000])) == 1


def test_a_refused_confirmation_request_is_posted_later(ctx, make_run, clock):
    from bot import confirmations as cf
    from bot.confirm_views import ConfirmView
    from test_approve import PARTIES_CHANNEL
    from test_party_edit import two_parties
    run, slot, (a, b), thread, chan = two_parties(ctx, make_run)
    gate = blockable(thread, "send")
    assert run_async(cf.thread_prompt(ctx, slot, ping=["1"]))
    [row] = ctx.db.retries_of(100)
    assert row["kind"] == "thread_prompt" and row["channel_id"] == str(PARTIES_CHANNEL)
    gate["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([row["what"]], [])
    last = thread.sent[-1]
    assert isinstance(last["view"], ConfirmView) and [u.id for u in last["allowed_mentions"].users] == [1]


def test_a_refused_party_message_update_is_made_later(ctx, make_run, clock):
    from bot import parties
    from test_party_edit import two_parties
    run, slot, (a, b), thread, chan = two_parties(ctx, make_run)
    real, state = thread.get_partial_message, {"blocked": True}

    def get_partial_message(mid):
        msg = real(mid)
        if state["blocked"]:
            async def edit(**kw):
                raise forbidden()
            msg.edit = edit
        return msg
    thread.get_partial_message = get_partial_message
    assert run_async(parties.refresh_party_message(ctx, a))
    [row] = ctx.db.retries_of(100)
    assert row["kind"] == "party_message"
    state["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([row["what"]], [])
    assert len(thread.edits) == 1


def test_a_refused_rate_button_is_posted_later_not_every_minute(ctx, make_run, clock):
    from bot.posting import post_rating_prompts
    from bot.views import RatePromptView
    from test_party_threads import ended_two_parties
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    t1 = chan.threads[int(p1["thread_id"])]
    gate = blockable(t1, "send")
    assert run_async(post_rating_prompts(ctx)) == 1
    assert run_async(post_rating_prompts(ctx)) == 0
    [row] = ctx.db.retries_of(100)
    assert row["kind"] == "rate_prompt"
    gate["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([row["what"]], [])
    assert isinstance(t1.sent[-1]["view"], RatePromptView) and "This party has ended" in t1.sent[-1]["content"]


def test_refused_thread_changes_from_the_slot_editor_are_made_later(ctx, make_run, clock):
    from test_party_edit import apply, two_parties
    run, slot, (a, b), thread, chan = two_parties(ctx, make_run)
    member_gate, send_gate = blockable(thread, "remove_user"), blockable(thread, "send")
    result, ids, problems = apply(ctx, slot, [{"op": "remove", "party": a, "player": "8",
                                               "reason": {"code": "cant_make_it", "text": ""}}])
    assert not result.errors and "8" not in {m["discord_id"] for m in ctx.db.party_members(a)}
    assert any("by myself" in p for p in problems)
    assert sorted(r["kind"] for r in ctx.db.retries_of(100)) == ["thread_members", "thread_note"]
    member_gate["blocked"] = send_gate["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    done, failing = run_async(retries.run_due(ctx))
    assert len(done) == 2 and not failing
    assert thread.removed == [8] and "A Caster seat is open" in thread.sent[-1]["content"]


# ---------------------------------------------------------------- review fixes

def test_parties_posted_late_ping_each_player_once(ctx, make_run, clock, monkeypatch):
    from bot.confirm_views import ConfirmView
    from test_approve import FakeParties, FakeThread, approve, attach, party_posts, setup_day
    run, ids = setup_day(ctx, make_run)
    chan = FakeParties()
    attach(ctx, chan)
    state, real = {"blocked": True}, FakeThread.send

    async def send(self, *a, **kw):
        if state["blocked"]:
            raise forbidden()
        return await real(self, *a, **kw)
    monkeypatch.setattr(FakeThread, "send", send)
    approve(ctx)
    assert [r["kind"] for r in ctx.db.retries_of(100)] == ["post_day"]   # the prompt is part of posting the day
    state["blocked"] = False
    clock["now"] += timedelta(minutes=10)
    run_async(retries.run_due(ctx))
    t = chan.threads[7000]
    assert len(party_posts(t)) == 1 and len([m for m in t.sent if isinstance(m.get("view"), ConfirmView)]) == 1


def test_a_refused_starts_soon_reminder_stores_nothing(ctx, make_run, clock):
    from datetime import datetime, timezone
    from bot.confirmations import send_confirmation_reminders
    from test_party_edit import two_parties
    run, slot, (a, b), thread, chan = two_parties(ctx, make_run)
    blockable(thread, "send")
    clock["now"] = datetime(2026, 11, 2, 21, 0, tzinfo=timezone.utc)      # an hour before the slot
    run_async(send_confirmation_reminders(ctx))
    assert ctx.db.retries_of(100) == []                                   # the reminder loop retries it itself


def test_parties_of_slots_that_are_over_are_not_posted_late(ctx, make_run, clock):
    from datetime import datetime, timezone
    from test_approve import FakeParties, approve, attach, setup_day
    run, ids = setup_day(ctx, make_run)
    chan = FakeParties()
    attach(ctx, chan)
    gate = blockable(chan, "create_thread")
    clock["now"] = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    approve(ctx)
    gate["blocked"] = False
    clock["now"] = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)      # the slot was on the 2nd
    assert run_async(retries.run_due(ctx)) == ([], [])
    assert chan.threads == {} and ctx.db.retries_of(100) == []


def test_a_party_message_whose_thread_is_gone_is_dropped(ctx, make_run, clock):
    from bot import parties
    from test_party_edit import two_parties
    run, slot, (a, b), thread, chan = two_parties(ctx, make_run)

    def get_partial_message(mid):
        class M:
            async def edit(self, **kw):
                raise forbidden()
        return M()
    thread.get_partial_message = get_partial_message
    run_async(parties.refresh_party_message(ctx, a))
    del chan.threads[thread.id]                                           # deleted by hand meanwhile
    clock["now"] += timedelta(minutes=10)
    assert run_async(retries.run_due(ctx)) == ([], []) and ctx.db.retries_of(100) == []


def test_a_retry_refused_again_in_another_channel_moves_there(ctx, clock):
    s = server(ctx)
    add(ctx, 1, channel=PARTIES)
    add(ctx, 1, channel=OTHER)
    assert ctx.db.retries_of(G)[0]["channel_id"] == str(OTHER)
    assert len(s.chans[REMIND].sent) == 2 and f"<#{OTHER}>" in s.chans[REMIND].sent[-1]


def test_everyone_pending_stays_everyone_when_merged(ctx, clock):
    server(ctx)
    add(ctx, 1, payload={"ping": None})
    add(ctx, 1, payload={"ping": ["5"]})
    assert retries.payload_of(ctx.db.retries_of(G)[0])["ping"] is None


# ---------------------------------------------------------------- an organizers' channel the bot cannot use

def guild_where(ctx, it, can_post):
    """A server whose reminder channel the bot can (or cannot) post in, attached to the interaction."""
    me = SimpleNamespace(id=999)
    allowed = SimpleNamespace(view_channel=can_post, send_messages=can_post, create_public_threads=True,
                              send_messages_in_threads=True, manage_threads=True)
    chan = SimpleNamespace(id=REMIND, mention=f"<#{REMIND}>", permissions_for=lambda who: allowed)
    it.guild = SimpleNamespace(id=100, me=me, get_channel=lambda cid: chan if cid == REMIND else None,
                               get_role=lambda rid: None)

    async def get(cid):
        return chan
    ctx.get_channel = get
    ctx.db.set_guild_setting(G, "reminder_channel_id", REMIND)
    return chan


def test_settings_show_warns_when_i_cannot_post_in_a_set_channel(ctx):
    it = organizer()
    guild_where(ctx, it, can_post=False)
    run_async(handlers.settings_show(ctx, it))
    assert f"I can't post in <#{REMIND}>" in it.text
    ok = organizer()
    guild_where(ctx, ok, can_post=True)
    run_async(handlers.settings_show(ctx, ok))
    assert "can't post" not in ok.text


def test_organizer_replies_say_when_my_warnings_cannot_reach_them(ctx, make_run):
    from bot import hub
    make_run()
    it = organizer()
    guild_where(ctx, it, can_post=False)
    run_async(hub.start(ctx, it))
    assert "organizers' channel" in it.text and "don't reach you" in it.text
    it = organizer()
    guild_where(ctx, it, can_post=False)
    add(ctx, 1)
    run_async(handlers.settings_retry(ctx, it))
    assert "don't reach you" in it.text
    fine = organizer()
    guild_where(ctx, fine, can_post=True)
    run_async(hub.start(ctx, fine))
    assert "don't reach you" not in fine.text


def test_no_organizers_channel_is_mentioned_only_while_something_waits(ctx, make_run):
    from bot import hub
    make_run()
    it = organizer()
    run_async(hub.start(ctx, it))
    assert "nowhere to go" not in it.text
    run_async(retries.add(ctx, "test", 1, guild_id=G, channel_id=PARTIES, what="x"))
    it = organizer()
    it.guild = SimpleNamespace(id=100, me=None, get_channel=lambda cid: None)
    run_async(hub.start(ctx, it))
    assert "nowhere to go" in it.text
