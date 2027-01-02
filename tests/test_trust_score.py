"""Trust per player and fight: backed claims, party-end checks, reports, the record elsewhere, overrides."""
from datetime import timedelta

import pytest

from bot import progscore
from bot.db import iso
from bot.trust import Trust, combine, events_of, trust_of
from conftest import NOW
from test_votes import D2, ENDED, at, two_parties


def setup(ctx, make_run, clock, snapshot=True):
    run, pa, pb = two_parties(ctx, make_run)
    return run, pa


def char(ctx, uid, confirmed=None, confirmed_utc=None):
    """Give player uid a verified character whose FFLogs-confirmed checkpoint on the run's fight is `confirmed`."""
    cid = ctx.db.conn.execute(
        "INSERT INTO characters (discord_id, lodestone_id, name, world, fflogs_id, verified_utc) "
        "VALUES (?, ?, ?, 'Exodus', ?, 'x') RETURNING id", (str(uid), f"L{uid}", f"Char {uid}", 1000 + uid)).fetchone()["id"]
    if confirmed is not None:
        enc = progscore.load_doc(ctx.cfg, ctx.db.fight(1))["encounter_id"]
        ctx.db.conn.execute("INSERT INTO prog_scores (character_id, encounter, state, updated_utc, confirmed_idx, "
                            "confirmed_utc) VALUES (?, ?, '{}', ?, ?, ?)",
                            (cid, enc, iso(NOW), confirmed, iso(confirmed_utc or NOW)))
    ctx.db.conn.commit()
    return cid


def snapshot(ctx, run, when=NOW):
    ctx.db.take_snapshot(run["id"], D2, ctx.cfg, when)


def test_a_new_player_is_medium(ctx):
    assert trust_of(ctx.db, ctx.cfg, ["7"], 1, NOW)["7"] == Trust(0.5, "medium", 0, None)


def test_combine_uses_the_record_elsewhere():
    assert combine({1: [1, 1]}, 1, 3) == pytest.approx(0.7)                      # new player: high after two
    elsewhere = {2: [1] * 9, 1: [0]}                                              # T_2 = (1.5 + 9) / 12 = 0.875
    assert combine(elsewhere, 1, 3) == pytest.approx((0.875 * 3 + 0) / 4)        # medium after one report
    assert combine({}, 1, 3) == 0.5


def test_a_backed_claim_is_an_event(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    char(ctx, 1, confirmed=2, confirmed_utc=NOW - timedelta(days=5))           # claims 0, FFLogs shows 2
    snapshot(ctx, run)
    assert events_of(ctx.db, ctx.cfg, ["1"], NOW + timedelta(hours=1))[("1", 1)] == [1]
    assert trust_of(ctx.db, ctx.cfg, ["1"], 1, NOW + timedelta(hours=1))["1"].value == pytest.approx(2.5 / 4)


def test_a_claim_confirmed_soon_after_counts_late_does_not(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 3 WHERE fight_id = 1 AND discord_id IN ('1', '2')")
    char(ctx, 1, confirmed=3, confirmed_utc=NOW + timedelta(days=10))
    char(ctx, 2, confirmed=3, confirmed_utc=NOW + timedelta(days=40))
    snapshot(ctx, run)
    got = events_of(ctx.db, ctx.cfg, ["1", "2"], NOW + timedelta(days=50))
    assert got.get(("1", 1)) == [1] and ("2", 1) not in got


def test_unbacked_needs_thirty_days_and_play_since(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 5 WHERE fight_id = 1 AND discord_id IN ('1', '2')")
    char(ctx, 1, confirmed=1)
    char(ctx, 2, confirmed=1)
    snapshot(ctx, run)
    ctx.db.upsert_progress("L1", 1, {"last_played_utc": iso(NOW + timedelta(days=20))}, NOW)   # played since
    assert ("1", 1) not in events_of(ctx.db, ctx.cfg, ["1"], NOW + timedelta(days=20))        # too early
    got = events_of(ctx.db, ctx.cfg, ["1", "2"], NOW + timedelta(days=31))
    assert got[("1", 1)] == [0] and ("2", 1) not in got                                         # 2 never played since


def ended(ctx, clock, pa, reached, target=0):
    at(clock, ENDED)
    ctx.db.conn.execute("UPDATE parties SET target_idx = ? WHERE id = ?", (target, pa))
    ctx.db.end_party(pa, ctx.now(), "auto", 120)
    ctx.db.set_party_fflogs(pa, "checked", reached, 1, 8, ctx.now())


def test_a_party_that_reached_its_target_counts_for_a_player_without_logs(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    snapshot(ctx, run)
    ended(ctx, clock, pa, reached=3, target=2)
    assert trust_of(ctx.db, ctx.cfg, ["1"], 1, ctx.now() + timedelta(hours=1))["1"].events == 1


def test_a_party_that_fell_short_counts_nothing_without_a_report(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    snapshot(ctx, run)
    ended(ctx, clock, pa, reached=1, target=2)
    assert trust_of(ctx.db, ctx.cfg, ["1"], 1, ctx.now() + timedelta(hours=1))["1"].events == 0


def test_reports_count_dismissed_ones_do_not(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ended(ctx, clock, pa, reached=1, target=2)
    party = ctx.db.party(pa)
    ctx.db.replace_holdbacks(party, "2", [("1", "not_ready", ""), ("3", "needed_helpers", ""),
                                          ("4", "early_wipes", ""), ("5", "tired", "")], ctx.now())
    gone = ctx.db.conn.execute("SELECT id FROM party_holdbacks WHERE target_id = '4'").fetchone()["id"]
    ctx.db.dismiss_holdback(gone, "500", ctx.now())
    got = events_of(ctx.db, ctx.cfg, ["1", "3", "4", "5"], ctx.now() + timedelta(hours=1))
    assert got[("1", 1)] == [0] and got[("3", 1)] == [0.5] and ("4", 1) not in got and ("5", 1) not in got


def test_override_replaces_the_band(ctx):
    ctx.db.set_trust_override("7", 1, "low", "500", NOW)
    assert trust_of(ctx.db, ctx.cfg, ["7"], 1, NOW)["7"] == Trust(0.5, "low", 0, "low")


def test_a_claim_confirmed_late_is_never_unbacked(ctx, make_run, clock):
    """FFLogs moved past the claim only later (confirmed_utc moves with every new high): no event, never a 0."""
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 3 WHERE fight_id = 1 AND discord_id = '2'")
    char(ctx, 2, confirmed=5, confirmed_utc=NOW + timedelta(days=60))
    snapshot(ctx, run)
    ctx.db.upsert_progress("L2", 1, {"last_played_utc": iso(NOW + timedelta(days=60))}, NOW)
    assert ("2", 1) not in events_of(ctx.db, ctx.cfg, ["2"], NOW + timedelta(days=90))


def test_an_easy_claim_earns_nothing(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 1 WHERE fight_id = 1 AND discord_id IN ('1', '2', '3')")
    char(ctx, 1, confirmed=4, confirmed_utc=NOW - timedelta(days=5))            # three below what the logs showed: easy
    char(ctx, 2, confirmed=3, confirmed_utc=NOW - timedelta(days=5))            # two below: fine
    char(ctx, 3, confirmed=4, confirmed_utc=NOW + timedelta(days=5))            # got that far only afterwards: fine
    snapshot(ctx, run)
    got = events_of(ctx.db, ctx.cfg, ["1", "2", "3"], NOW + timedelta(days=6))
    assert ("1", 1) not in got and got[("2", 1)] == got[("3", 1)] == [1]
