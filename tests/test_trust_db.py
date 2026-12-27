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


def test_grace_inputs_count_parties_reach_and_reports(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    before = iso(ctx.now()) + "z"
    got = ctx.db.grace_inputs(["1", "3", "9"], run["fight_id"], before, ["not_ready", "early_wipes"], 1)
    assert got["1"] == {"parties": 1, "reported": True, "reached": 3}
    assert got["3"]["reported"] is False                     # dismissed
    assert "9" not in got                                    # pb never ended
    two = ctx.db.grace_inputs(["1"], run["fight_id"], before, ["not_ready", "early_wipes"], 2)
    assert two["1"]["reported"] is False                     # one reporter is not enough at 2
    other = ctx.db.grace_inputs(["1"], run["fight_id"] + 1000, before, ["not_ready"], 1)
    assert other == {}                                       # another fight


def test_grace_inputs_skip_helper_seats_self_reports_and_other_reasons(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE party_members SET is_helper = 1 WHERE party_id = ? AND discord_id = '4'", (pa,))
    ctx.db.conn.commit()
    ctx.db.replace_holdbacks(ctx.db.party(pa), "5", [("5", "not_ready", ""), ("6", "tired", "")], ctx.now())
    got = ctx.db.grace_inputs(["4", "5", "6"], run["fight_id"], iso(ctx.now()) + "z", ["not_ready"], 1)
    assert "4" not in got and got["5"]["reported"] is False and got["6"]["reported"] is False


def _party_ids(ctx):
    return {p["discord_id"] for p in ctx.db.trust_inputs(["1", "2", "4", "5"], iso(ctx.now()) + "z")["parties"]}


def test_a_no_show_missing_from_the_log_gets_no_party_credit(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    party = ctx.db.party(pa)
    ctx.db.replace_holdbacks(party, "6", [("4", "late_noshow", ""), ("5", "late_noshow", "")], ctx.now())
    ctx.db.set_party_fflogs_members(pa, {"1": True, "2": False, "4": False, "5": True})
    # 4: reported and not in the log → left out; 5: reported but the log has them; 2: not in the log, nobody reported
    assert _party_ids(ctx) == {"1", "2", "5"}


def test_a_dismissed_no_show_report_does_not_count(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.replace_holdbacks(ctx.db.party(pa), "6", [("4", "late_noshow", "")], ctx.now())
    hid = ctx.db.conn.execute("SELECT id FROM party_holdbacks WHERE target_id = '4'").fetchone()["id"]
    ctx.db.dismiss_holdback(hid, "500", ctx.now())
    ctx.db.set_party_fflogs_members(pa, {"4": False})
    assert "4" in _party_ids(ctx)


def test_parties_checked_before_members_were_stored_keep_their_credit(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.replace_holdbacks(ctx.db.party(pa), "6", [("4", "late_noshow", "")], ctx.now())
    assert "4" in _party_ids(ctx)


def test_test_parties_give_no_trust(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE runs SET is_test = 1 WHERE id = ?", (run["id"],))
    ctx.db.conn.commit()
    got = ctx.db.trust_inputs(["1"], iso(ctx.now()) + "z")
    assert got["parties"] == [] and got["claims"] == [] and got["holdbacks"] == []
