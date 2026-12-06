"""/debug testing commands: make parties with a real member, clear a day, run the thread cleanup now."""
from datetime import timedelta

from bot import confirmations as cf
from bot import debug_tools
from bot.seed import is_fake
from bot.votes import slot_end
from conftest import run_async
from test_approve import D2, attach
from test_party_threads import Channel, approve, two_parties

ME = "424242"


def make(ctx, run, count=2, **kw):
    return run_async(debug_tools.make_parties(ctx, run, D2, ME, "Emi", count=count, actor_id="1", **kw))


def test_make_parties_puts_the_member_in_x_parties_one_per_slot_posted_in_threads(ctx, make_run, clock):
    run = make_run(per_day=True)
    chan = Channel()
    attach(ctx, chan)
    lines = make(ctx, run, count=2, role="regen")
    parties = ctx.db.parties(run["id"])
    assert len(parties) == 2 and len({p["slot_id"] for p in parties}) == 2           # one party per slot
    for p in parties:
        ms = {m["discord_id"]: m["role"] for m in ctx.db.party_members(p["id"])}
        assert ms[ME] == "regen" and len(ms) == 8 and all(is_fake(d) for d in ms if d != ME)
        assert p["status"] == "confirmed" and p["thread_id"] and p["message_id"]
        have = cf.statuses(ctx.db, p["slot_id"])
        assert all(have[d]["status"] == "confirmed" for d in ms if d != ME)          # the fakes need no answer
        [prompt] = [m for m in chan.threads[int(p["thread_id"])].sent if "allowed_mentions" in m and m.get("view")
                    and "confirm" in (m.get("content") or "").lower()]
        assert {str(u.id) for u in prompt["allowed_mentions"].users} == {ME}
    assert "Created 2 parties" in "\n".join(lines)


def test_make_parties_starts_at_a_time_and_refuses_more_parties_than_slots(ctx, make_run, clock):
    run = make_run(per_day=True)
    attach(ctx, Channel())
    slots = ctx.db.slots_on(run["id"], D2)
    lines = make(ctx, run, count=1, time=slots[-1]["slot_key"][11:16])
    assert [p["slot_id"] for p in ctx.db.parties(run["id"])] == [slots[-1]["id"]]
    assert "only" in "\n".join(make(ctx, run, count=len(slots) + 1)).lower()
    assert "no slot" in "\n".join(make(ctx, run, count=1, time="03:17")).lower()
    assert lines


def test_clear_day_deletes_every_party_and_its_thread(ctx, make_run, clock):
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    threads = [chan.threads[int(p["thread_id"])] for p in ctx.db.parties(run["id"])]
    lines = run_async(debug_tools.clear_day(ctx, run, D2))
    assert ctx.db.parties(run["id"]) == [] and all(t.deleted for t in threads)
    assert not cf.statuses(ctx.db, ctx.db.slots_on(run["id"], D2)[0]["id"])
    assert "Deleted 2 parties" in "\n".join(lines)


def test_cleanup_now_ignores_the_day_count_but_not_the_end(ctx, make_run, clock):
    run, ids = two_parties(ctx, make_run)
    chan = Channel()
    attach(ctx, chan)
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    end = slot_end(ctx.db.party(p1["id"]))
    clock["now"] = end - timedelta(minutes=5)
    assert "0 thread" in "\n".join(run_async(debug_tools.cleanup_now(ctx, run, D2)))     # not ended yet
    clock["now"] = end
    assert "2 thread" in "\n".join(run_async(debug_tools.cleanup_now(ctx, run, D2)))
    assert all(chan.threads[int(p["thread_id"])].deleted for p in (p1, p2))


def test_the_debug_commands_answer_organizers_only(ctx, make_run, clock):
    from types import SimpleNamespace
    from bot import handlers
    from conftest import organizer, player
    run = make_run(per_day=True)
    attach(ctx, Channel())
    member = SimpleNamespace(id=int(ME), display_name="Emi")
    it = player(5)
    run_async(handlers.debug_parties(ctx, it, member, D2))
    assert ctx.db.parties(run["id"]) == []
    it = organizer()
    run_async(handlers.debug_parties(ctx, it, member, D2, count=2))
    assert "Created 2 parties" in it.text and len(ctx.db.parties(run["id"])) == 2
    it = organizer()
    run_async(handlers.debug_clear_day(ctx, it, D2))
    assert "Deleted 2 parties" in it.text and ctx.db.parties(run["id"]) == []
    it = organizer()
    run_async(handlers.debug_cleanup(ctx, it, D2))
    assert "Deleted 0 thread" in it.text


def test_ratings_close_when_the_thread_is_deleted_early(ctx, make_run, clock):
    from bot.votes import check_rater, rateable_parties
    run, ids = two_parties(ctx, make_run)
    attach(ctx, Channel())
    approve(ctx)
    p1, p2 = ctx.db.parties(run["id"])
    clock["now"] = slot_end(ctx.db.party(p1["id"]))
    voter = str(ids[0][0])
    assert [p["party_id"] for p in rateable_parties(ctx, voter)] == [p1["id"]]
    run_async(debug_tools.cleanup_now(ctx, run, D2))
    assert rateable_parties(ctx, voter) == []
    _, why = check_rater(ctx.db, ctx.cfg, clock["now"], voter, p1["id"])
    assert "thread was deleted" in why
