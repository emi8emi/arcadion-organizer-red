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
