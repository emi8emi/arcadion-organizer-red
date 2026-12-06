"""What trust reads from the database: claims at snapshots, ended parties with their FFLogs check, reports."""
from bot.db import iso
from conftest import NOW
from test_votes import D2, ENDED, at, two_parties


def setup(ctx, make_run, clock):
    run, pa, pb = two_parties(ctx, make_run)             # players 1-8 in pa, 9-16 in pb, both confirmed on D2
    ctx.db.take_snapshot(run["id"], D2, ctx.cfg, NOW)
    at(clock, ENDED)
    ctx.db.end_party(pa, ctx.now(), "auto", 120)
    ctx.db.set_party_fflogs(pa, "checked", 3, 1, 8, ctx.now())
    party = ctx.db.party(pa)
    ctx.db.replace_holdbacks(party, "2", [("1", "not_ready", ""), ("3", "early_wipes", "")], ctx.now())
    gone = ctx.db.conn.execute("SELECT id FROM party_holdbacks WHERE target_id = '3'").fetchone()["id"]
    ctx.db.dismiss_holdback(gone, "500", ctx.now())
    return run, pa


def test_trust_inputs(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    got = ctx.db.trust_inputs(["1", "3", "9"], iso(ctx.now()) + "z")
    claims = {(c["run_id"], c["discord_id"]): c for c in got["claims"]}
    assert set(claims) == {(run["id"], "1"), (run["id"], "3"), (run["id"], "9")}
    assert claims[run["id"], "1"]["fight_id"] == run["fight_id"] and "prog_index" in claims[run["id"], "1"].keys()
    parties = {p["discord_id"]: p for p in got["parties"]}
    assert set(parties) == {"1", "3"} and parties["1"]["reached_idx"] == 3 and parties["1"]["target_idx"] == 0
    assert [(h["target_id"], h["reason"]) for h in got["holdbacks"]] == [("1", "not_ready")]


def test_nothing_after_the_cutoff_counts(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    got = ctx.db.trust_inputs(["1"], iso(NOW))           # before the party ended and the report came in
    assert got["parties"] == [] and got["holdbacks"] == []


def test_last_party_end(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    got = ctx.db.last_party_end(["1", "9"], run["fight_id"], iso(ctx.now()) + "z")
    assert got == {"1": ctx.db.party(pa)["ended_utc"]}
