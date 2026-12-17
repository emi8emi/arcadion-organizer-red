"""One thread per approved party, deleted some days after the party ended (migration 0020)."""
from conftest import NOW


def _party(ctx, make_run):
    from test_approve import setup_day
    run, ids = setup_day(ctx, make_run)
    return run, ctx.db.parties(run["id"])[0]


def test_a_party_keeps_its_own_thread_and_the_slots(ctx, make_run):
    run, p = _party(ctx, make_run)
    ctx.db.set_slot_thread(p["slot_id"], 55)
    assert ctx.db.party_thread_id(ctx.db.party(p["id"])) == "55"          # posted before: the slot's thread
    ctx.db.set_party_thread(p["id"], 66)
    row = ctx.db.party(p["id"])
    assert row["thread_id"] == "66" and row["slot_thread_id"] == "55"
    assert ctx.db.party_thread_id(row) == "66"
    assert ctx.db.party_thread_id(ctx.db.parties(run["id"])[0]) == "66"   # a plain parties row works too


def test_cleanup_days_default_zero_and_set(ctx):
    assert ctx.db.guild_cleanup_days("1") is None
    ctx.db.set_guild_cleanup_days("1", 0)
    assert ctx.db.guild_cleanup_days("1") == 0                            # 0 is a value, not "unset"
    ctx.db.set_guild_cleanup_days("1", 5)
    assert ctx.db.guild_cleanup_days("1") == 5
    ctx.db.set_guild_cleanup_days("1", None)
    assert ctx.db.guild_cleanup_days("1") is None


def test_party_prompt_upsert_keeps_the_reminder(ctx, make_run):
    run, p = _party(ctx, make_run)
    assert ctx.db.party_prompt(p["id"]) is None
    ctx.db.save_party_prompt(p["id"], 66, 1, NOW, reminded=True)
    ctx.db.save_party_prompt(p["id"], 66, 2, NOW)
    row = ctx.db.party_prompt(p["id"])
    assert row["message_id"] == "2" and row["reminded_utc"]


def test_thread_deleted_marks(ctx, make_run):
    run, p = _party(ctx, make_run)
    ctx.db.set_party_thread(p["id"], 66)
    ctx.db.set_slot_thread(p["slot_id"], 55)
    assert [r["id"] for r in ctx.db.party_threads_to_clean()] == [p["id"]]
    assert [r["id"] for r in ctx.db.slot_threads_to_clean()] == [p["slot_id"]]
    ctx.db.mark_party_thread_deleted(p["id"], NOW)
    ctx.db.mark_slot_thread_deleted(p["slot_id"], NOW)
    assert ctx.db.party_threads_to_clean() == [] and ctx.db.slot_threads_to_clean() == []


# ---------------------------------------------------------------- Task 2: a thread per party

from bot import confirmations as cf                                     # noqa: E402
from bot.confirm_views import ConfirmView                               # noqa: E402
from conftest import S2, add_party_players, run_async                   # noqa: E402
from test_approve import D2, FakeParties, FakeThread, approve, attach, party_posts   # noqa: E402

ROLES8 = ["main_tank", "off_tank", "regen", "shield", "melee", "melee", "ranged", "caster"]


class Thread(FakeThread):
    def __init__(self, id, name):
        super().__init__(id, name)
        self.added, self.removed, self.deleted = [], [], False

    async def add_user(self, user):
        self.added.append(str(user.id))

    async def remove_user(self, user):
        self.removed.append(str(user.id))

    async def delete(self):
        self.deleted = True

    def get_partial_message(self, message_id):
        thread = self

        class Msg:
            async def edit(self, **kw):
                thread.sent.append({"edit": message_id, **kw})

            async def delete(self):
                thread.sent.append({"deleted": message_id})
        return Msg()


class Channel(FakeParties):
    async def create_thread(self, name, type=None, auto_archive_duration=None):
        t = Thread(7000 + len(self.threads), name)
        self.threads[t.id] = t
        return t


def two_parties(ctx, make_run):
    """One slot (S2) with two approved-ready draft parties of 8: players 1-8 and 9-16."""
    from bot.solver_io import build_signups, fingerprint, import_draft
    run = make_run(per_day=True)
    ids = [add_party_players(ctx, run, [S2], first_id=1 + 8 * k) for k in range(2)]
    data, _ = build_signups(ctx.db, run, ctx.cfg, D2, ctx.now())
    draft = {"version": 1, "input_fingerprint": fingerprint(data), "unfilled_slots": [], "unmatched_players": [],
             "parties": [{"slot": S2, "party": k, "target": {"index": 0, "name": "P1 Fresh"},
                          "members": [{"player": i, "role": r, "helper": False, "placed_down": False, "distance": 0}
                                      for i, r in zip(ids[k], ROLES8)]} for k in range(2)]}
    import_draft(ctx.db, run, draft, ctx.cfg, D2)
    return run, ids


def prompts(thread):
    return [m for m in thread.sent if isinstance(m.get("view"), ConfirmView) and "content" in m]


def test_approving_creates_one_thread_per_party_with_its_own_prompt(ctx, make_run, clock):
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    assert sorted(t.name for t in chan.threads.values()) == ["UWU week 1 · Mon 02 Nov 5:00 PM ET · Party 1",
                                                             "UWU week 1 · Mon 02 Nov 5:00 PM ET · Party 2"]
    parties = ctx.db.parties(run["id"])
    for p, mine, theirs in zip(parties, ids, reversed(ids)):
        thread = chan.threads[int(p["thread_id"])]
        assert len(party_posts(thread)) == 1 and party_posts(thread)[0]["content"].startswith(f"**Party {p['party_index'] + 1}**")
        [prompt] = prompts(thread)
        assert all(f"<@{i}>" in prompt["content"] for i in mine)
        assert not any(f"<@{i}>" in prompt["content"] for i in theirs)
        assert {str(u.id) for u in prompt["allowed_mentions"].users} == {str(i) for i in mine}
        assert ctx.db.party_prompt(p["id"])["channel_id"] == p["thread_id"]
    assert all(s["thread_id"] is None for s in ctx.db.run_slots(run["id"]))   # no shared slot thread any more


def test_a_confirmation_refreshes_only_that_partys_prompt(ctx, make_run, clock):
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    slot_id = p1["slot_id"]
    cf.answer(ctx.db, run["id"], slot_id, str(ids[0][0]), "confirmed", ctx.now())
    run_async(cf.refresh_prompts(ctx, slot_id))
    t1, t2 = chan.threads[int(p1["thread_id"])], chan.threads[int(p2["thread_id"])]
    edit = [m for m in t1.sent if "edit" in m][-1]
    assert f"✅ <@{ids[0][0]}>" in edit["content"] and f"<@{ids[1][0]}>" not in edit["content"]
    assert all(f"<@{ids[0][0]}>" not in m.get("content", "") for m in t2.sent if "edit" in m)


def test_the_reminder_goes_to_each_party_thread_once(ctx, make_run, clock):
    from datetime import timedelta
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    for i in ids[1]:                                                    # party 2 all confirmed: nothing to remind
        cf.answer(ctx.db, run["id"], p1["slot_id"], str(i), "confirmed", ctx.now())
    from bot.db import parse_iso
    clock["now"] = parse_iso(cf.get_slot(ctx.db, p1["slot_id"])["start_utc"]) - timedelta(hours=1)
    assert run_async(cf.send_confirmation_reminders(ctx)) == 1
    assert run_async(cf.send_confirmation_reminders(ctx)) == 0
    t1, t2 = chan.threads[int(p1["thread_id"])], chan.threads[int(p2["thread_id"])]
    assert len(prompts(t1)) == 2 and "starts soon" in prompts(t1)[-1]["content"]
    assert len(prompts(t2)) == 1


def test_a_party_posted_before_keeps_using_the_slot_thread(ctx, make_run, clock):
    from test_approve import setup_day
    run, ids = setup_day(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    p = ctx.db.parties(run["id"])[0]
    ctx.db.conn.execute("UPDATE parties SET status = 'confirmed' WHERE id = ?", (p["id"],))
    ctx.db.conn.commit()
    legacy = run_async(chan.create_thread("old slot thread"))
    ctx.db.set_slot_thread(p["slot_id"], legacy.id)
    ctx.db.set_party_message(p["id"], 1)
    assert run_async(cf.thread_prompt(ctx, p["slot_id"])) == ""
    assert len(prompts(legacy)) == 1 and len(chan.threads) == 1           # no new thread for an announced party
    from bot.party_views import _say_in_thread
    run_async(_say_in_thread(ctx, ctx.db.party(p["id"]), "help!"))
    assert legacy.sent[-1]["content"] == "help!"
    run_async(chan.create_thread("x"))                                    # a party thread exists elsewhere: unused
    assert cf.thread_url(run, ctx.db.party_thread_id(ctx.db.party(p["id"]))).endswith(f"/{legacy.id}")


def test_the_dm_after_confirming_links_the_players_party_thread(ctx, make_run, clock):
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    text = cf.confirmation_dm_text(ctx.db, run, cf.get_slot(ctx.db, p1["slot_id"]), str(ids[1][0]))
    assert "**Party 2**" in text and text.rstrip().endswith(f"/{p2['thread_id']}")


def test_moving_a_player_changes_both_party_threads(ctx, make_run, clock):
    from bot import party_edit
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    ctx.db.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = ?", (p2["id"], str(ids[1][7])))
    ctx.db.conn.commit()                                                 # party 2 is one short: room to move
    result, _, problems = run_async(party_edit.apply(ctx, run["guild_id"], p1["slot_id"],
                                                     [{"op": "move", "player": str(ids[0][7]), "to": p2["id"]}], "500"))
    assert not result.errors
    t1, t2 = chan.threads[int(p1["thread_id"])], chan.threads[int(p2["thread_id"])]
    assert t1.removed == [str(ids[0][7])] and t2.added == [str(ids[0][7])]
    for t in (t1, t2):                                                   # both parties hear about it
        assert any("moves from party 1 to party 2" in (m.get("content") or "") for m in t.sent)


def test_deleting_a_party_deletes_its_own_thread(ctx, make_run, clock):
    from bot import party_edit
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p2 = ctx.db.parties(run["id"])[1]
    thread = chan.threads[int(p2["thread_id"])]
    problems, error = run_async(party_edit.disband(ctx, run["guild_id"], p2["slot_id"], p2["id"], "500",
                                                    reason_code="other", reason_text="test"))
    assert not error
    assert thread.deleted


# ---------------------------------------------------------------- Task 3: ratings per party, window follows the thread

def ended_two_parties(ctx, make_run, clock):
    """Two approved parties in their own threads, the clock just after the slot ended."""
    from bot.db import parse_iso
    from bot.votes import slot_end
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    end = slot_end(ctx.db.party(p1["id"]))
    clock["now"] = end
    return run, ids, chan, (p1, p2), end


def test_each_party_gets_its_rate_button_in_its_own_thread(ctx, make_run, clock):
    from bot.posting import post_rating_prompts
    from bot.views import RatePromptView
    run, ids, chan, parties, end = ended_two_parties(ctx, make_run, clock)
    assert run_async(post_rating_prompts(ctx)) == 2
    for p in parties:
        msg = chan.threads[int(p["thread_id"])].sent[-1]
        assert isinstance(msg["view"], RatePromptView)
        assert [c.item.custom_id for c in msg["view"].children] == [f"rate:{p['id']}"]
        assert "Please share your feedback" in msg["content"]
    assert run_async(post_rating_prompts(ctx)) == 0


def test_the_rating_window_closes_with_the_thread(ctx, make_run, clock):
    from datetime import timedelta
    from bot.votes import check_rater
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    voter = str(ids[0][0])
    assert check_rater(ctx.db, ctx.cfg, end + timedelta(hours=47), voter, p1["id"])[0] is not None
    _, why = check_rater(ctx.db, ctx.cfg, end + timedelta(hours=49), voter, p1["id"])
    assert "thread was deleted" in why
    ctx.db.set_guild_cleanup_days(run["guild_id"], 0)                    # never deleted: the old 72 hours
    assert check_rater(ctx.db, ctx.cfg, end + timedelta(hours=71), voter, p1["id"])[0] is not None
    assert check_rater(ctx.db, ctx.cfg, end + timedelta(hours=73), voter, p1["id"])[0] is None
    ctx.db.set_guild_cleanup_days(run["guild_id"], 5)
    assert check_rater(ctx.db, ctx.cfg, end + timedelta(days=4), voter, p1["id"])[0] is not None


# ---------------------------------------------------------------- Task 4: cleanup and the setting

import discord                                                          # noqa: E402
from types import SimpleNamespace                                       # noqa: E402
from datetime import timedelta                                          # noqa: E402
from bot import threads_cleanup                                         # noqa: E402
from test_approve import PARTIES_CHANNEL                                # noqa: E402


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


def cleanup(ctx):
    return run_async(threads_cleanup.cleanup_threads(ctx))


def test_a_party_thread_is_deleted_n_days_after_the_party_ended(ctx, make_run, clock):
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    clock["now"] = end - timedelta(hours=2)                              # party 1 ended early with the button
    ctx.db.end_party(p1["id"], clock["now"], "1", 60)
    clock["now"] = end + timedelta(days=2) - timedelta(hours=2, minutes=1)
    assert cleanup(ctx) == 0
    clock["now"] += timedelta(minutes=1)
    assert cleanup(ctx) == 1                                             # party 1 only: party 2 ran to the slot's end
    assert chan.threads[int(p1["thread_id"])].deleted and not chan.threads[int(p2["thread_id"])].deleted
    assert ctx.db.party(p1["id"])["thread_deleted_utc"]
    clock["now"] = end + timedelta(days=2)
    assert cleanup(ctx) == 1 and cleanup(ctx) == 0


def test_no_cleanup_with_zero_days(ctx, make_run, clock):
    run, ids, chan, parties, end = ended_two_parties(ctx, make_run, clock)
    ctx.db.set_guild_cleanup_days(run["guild_id"], 0)
    clock["now"] = end + timedelta(days=400)
    assert cleanup(ctx) == 0 and not any(t.deleted for t in chan.threads.values())


def test_a_thread_already_gone_is_marked_and_a_discord_hiccup_is_retried(ctx, make_run, clock):
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    clock["now"] = end + timedelta(days=2)
    real = ctx.get_channel

    async def get(cid):
        if cid == int(p1["thread_id"]):
            raise http_error(discord.NotFound, 404)
        if cid == int(p2["thread_id"]):
            raise http_error(discord.HTTPException, 503)
        return await real(cid)
    ctx.get_channel = get
    assert cleanup(ctx) == 0
    assert ctx.db.party(p1["id"])["thread_deleted_utc"] and not ctx.db.party(p2["id"])["thread_deleted_utc"]
    ctx.get_channel = real
    assert cleanup(ctx) == 1 and ctx.db.party(p2["id"])["thread_deleted_utc"]


def test_without_manage_threads_the_deletes_wait_and_the_organizers_are_told_once(ctx, make_run, clock):
    from bot import retries
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    told = []

    async def send(content=None, **kw):
        told.append(content)
    chan.send = send
    ctx.db.set_guild_setting(run["guild_id"], "reminder_channel_id", PARTIES_CHANNEL)
    for p in (p1, p2):
        async def refuse():
            raise http_error(discord.Forbidden, 403)
        chan.threads[int(p["thread_id"])].delete = refuse
    clock["now"] = end + timedelta(days=2)
    assert cleanup(ctx) == 0 and cleanup(ctx) == 0
    assert ctx.db.party(p1["id"])["thread_deleted_utc"] and ctx.db.party(p2["id"])["thread_deleted_utc"]
    assert len(told) == 1 and "Manage Threads" in told[0] and "/settings retry" in told[0]
    assert [r["kind"] for r in ctx.db.retries_of(run["guild_id"])] == ["delete_thread", "delete_thread"]
    for p in (p1, p2):                                                   # the permission is given
        t = chan.threads[int(p["thread_id"])]
        del t.delete
    clock["now"] += timedelta(minutes=10)
    done, failing = run_async(retries.run_due(ctx))
    assert len(done) == 2 and not failing
    assert all(chan.threads[int(p["thread_id"])].deleted for p in (p1, p2)) and "works again" in told[-1]


def test_an_old_slot_thread_waits_for_all_its_parties(ctx, make_run, clock):
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    legacy = run_async(chan.create_thread("old slot thread"))
    ctx.db.set_slot_thread(p1["slot_id"], legacy.id)
    ctx.db.conn.execute("UPDATE parties SET thread_id = NULL")         # both posted before per-party threads
    ctx.db.conn.commit()
    clock["now"] = end - timedelta(hours=3)
    ctx.db.end_party(p1["id"], clock["now"], "1", 30)
    clock["now"] = end + timedelta(days=2) - timedelta(minutes=1)        # party 1 is past 2 days, party 2 is not
    assert cleanup(ctx) == 0 and not legacy.deleted
    clock["now"] = end + timedelta(days=2)
    assert cleanup(ctx) == 1 and legacy.deleted
    assert cleanup(ctx) == 0


def test_settings_set_and_show_thread_cleanup_days(ctx):
    from bot import handlers
    from conftest import organizer
    it = organizer()
    it.user.guild_permissions = SimpleNamespace(manage_guild=True, administrator=False)
    run_async(handlers.settings_show(ctx, it))
    assert "**Thread cleanup:** 2 days after the party ends (bot default)" in it.text
    it = organizer()
    it.user.guild_permissions = SimpleNamespace(manage_guild=True, administrator=False)
    run_async(handlers.settings_set(ctx, it, thread_cleanup_days=5))
    assert ctx.db.guild_cleanup_days(it.guild_id) == 5 and "**Thread cleanup:** 5 days after the party ends" in it.text
    it = organizer()
    it.user.guild_permissions = SimpleNamespace(manage_guild=True, administrator=False)
    run_async(handlers.settings_set(ctx, it, thread_cleanup_days=0))
    assert "**Thread cleanup:** never" in it.text
    it = organizer()
    it.user.guild_permissions = SimpleNamespace(manage_guild=True, administrator=False)
    run_async(handlers.settings_clear(ctx, it, "thread_cleanup_days"))
    assert ctx.db.guild_cleanup_days(it.guild_id) is None and "(bot default)" in it.text


# ---------------------------------------------------------------- review fixes

def parties_in_one_slot(ctx, make_run, k):
    """One slot (S2) with k approved-ready draft parties of 8."""
    from bot.solver_io import build_signups, fingerprint, import_draft
    run = make_run(per_day=True)
    ids = [add_party_players(ctx, run, [S2], first_id=1 + 8 * n) for n in range(k)]
    data, _ = build_signups(ctx.db, run, ctx.cfg, D2, ctx.now())
    draft = {"version": 1, "input_fingerprint": fingerprint(data), "unfilled_slots": [], "unmatched_players": [],
             "parties": [{"slot": S2, "party": n, "target": {"index": 0, "name": "P1 Fresh"},
                          "members": [{"player": i, "role": r, "helper": False, "placed_down": False, "distance": 0}
                                      for i, r in zip(ids[n], ROLES8)]} for n in range(k)]}
    import_draft(ctx.db, run, draft, ctx.cfg, D2)
    return run, ids


def test_asking_one_party_refreshes_the_other_prompts_once(ctx, make_run, clock):
    run, ids = parties_in_one_slot(ctx, make_run, 4)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    slot_id = ctx.db.parties(run["id"])[0]["slot_id"]
    before = sum(len([m for m in t.sent if "edit" in m]) for t in chan.threads.values())
    assert run_async(cf.thread_prompt(ctx, slot_id, ping=[str(ids[0][0])])) == ""
    edits = sum(len([m for m in t.sent if "edit" in m]) for t in chan.threads.values()) - before
    assert edits <= 4                                   # one refresh of the slot's prompts, not one per party


def test_cleanup_skips_servers_that_keep_threads_and_threads_not_due(ctx, make_run, clock, monkeypatch):
    run, ids, chan, (p1, p2), end = ended_two_parties(ctx, make_run, clock)
    legacy = run_async(chan.create_thread("old slot thread"))
    ctx.db.set_slot_thread(p1["slot_id"], legacy.id)
    calls = []
    real = ctx.db.approved_parties_of_slot
    monkeypatch.setattr(ctx.db, "approved_parties_of_slot", lambda sid: calls.append(sid) or real(sid))
    clock["now"] = end + timedelta(hours=1)                              # not due for 2 days
    assert cleanup(ctx) == 0 and calls == []
    ctx.db.set_guild_cleanup_days(run["guild_id"], 0)
    clock["now"] = end + timedelta(days=30)
    assert cleanup(ctx) == 0 and calls == []                             # never: nothing is even looked at


def test_a_private_help_request_is_refused_when_the_organizers_channel_is_public(ctx, make_run, clock):
    from bot import party_views
    from conftest import player
    run, ids, chan, (p1, _), end = ended_two_parties(ctx, make_run, clock)
    ctx.db.set_guild_setting(run["guild_id"], "reminder_channel_id", PARTIES_CHANNEL)
    sent = []

    async def send(content=None, **kw):
        sent.append(content)
    chan.send = send
    everyone = SimpleNamespace(id=1)
    chan.guild = SimpleNamespace(default_role=everyone)
    chan.permissions_for = lambda target: SimpleNamespace(view_channel=target is everyone)
    modal = party_views.HelpModal(ctx, p1["id"])
    modal.note._value = "someone is rude"
    modal.who._values = ["private"]
    it = player(int(ids[0][0]))
    run_async(modal.on_submit(it))
    assert sent == [] and "everyone" in it.text.lower()
    chan.permissions_for = lambda target: SimpleNamespace(view_channel=target is not everyone)
    it = player(int(ids[0][0]))
    run_async(modal.on_submit(it))
    assert len(sent) == 1 and "someone is rude" in sent[0]
