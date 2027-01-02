"""What is kept to check trust with later: the pulls the lookups read, and trust's view of a party when it starts."""
from datetime import timedelta

from bot import prog_map, prog_scorer, progpoints, trust, trust_records
from bot.db import iso
from conftest import NOW, run_async
from test_prog_map import ANN, ScriptedLogs, ann, fpull, full, use_files  # noqa: F401  (full is autouse)
from test_trust_score import char, snapshot
from test_votes import ENDED, at, two_parties

MS = int(NOW.timestamp() * 1000)


def pulls(ctx):
    return {(r["report_code"], r["pull_id"]): r for r in ctx.db.conn.execute("SELECT * FROM fflogs_pulls")}


def test_a_scan_keeps_every_pull_it_read(ctx, tmp_path, full):  # noqa: F811
    t = use_files(ctx, tmp_path, "UWU")["UWU"]
    enc, zone, _ = t.encounters[0]
    fights = {"AAA": [fpull(1, enc, 0, 80.0, diff=0), fpull(2, enc, 2, 30.0, diff=0), fpull(3, enc, 1, 50.0, (5,), diff=0),
                      fpull(4, 999, 0, 10.0, diff=0)],
              "BBB": [fpull(1, enc, 0, 90.0, diff=0)]}
    full[0][("AAA", 2)] = 10
    logs = ScriptedLogs(reports=[("AAA", MS, zone), ("BBB", MS - 5000, zone)], fights=fights, actors={"AAA": ANN})
    ctx.cfg["cleanup_score_cap"] = 0
    ctx.fflogs = logs
    who = ann(ctx)
    run_async(prog_map.scan_character(ctx, who))
    asked = len(logs.queries)
    got = pulls(ctx)
    assert set(got) == {("AAA", 1), ("AAA", 2), ("AAA", 3), ("BBB", 1)}                     # not the other fight's
    best = got["AAA", 2]
    assert (best["present"], best["checkpoint_idx"], best["phase_abs"], best["duration_s"]) == (1, 10, 2, 600)
    assert best["started_utc"] == iso(NOW) and best["points_hash"] == progpoints.fingerprint(t.doc)
    assert got["AAA", 3]["present"] == 0 and got["AAA", 1]["checkpoint_idx"] is None
    if not logs.asked('code: "BBB") { masterData'):
        assert got["BBB", 1]["present"] is None                                             # nobody looked: unknown
    # saving costs nothing on FFLogs, and a later lookup that knows less takes nothing away
    trust_records.save_scan(ctx, who, [t], prog_map._matches, {"AAA": (MS, fights["AAA"])}, {}, {})
    again = pulls(ctx)
    assert len(logs.queries) == asked and len(again) == 4
    assert (again["AAA", 2]["present"], again["AAA", 2]["checkpoint_idx"]) == (1, 10)


def test_nothing_is_kept_by_a_dry_run(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "UWU")["UWU"]
    enc, zone, _ = t.encounters[0]
    ctx.fflogs = ScriptedLogs(reports=[("AAA", MS, zone)], fights={"AAA": [fpull(1, enc, 0, 80.0, diff=0)]},
                              actors={"AAA": ANN})
    run_async(prog_map.scan_character(ctx, ann(ctx), persist=False))
    assert not pulls(ctx)


def test_scored_party_pulls_are_kept_and_forgotten_with_the_character(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "UWU")["UWU"]
    who = ann(ctx)
    state = prog_scorer.new_state(t.doc, "Ann Tank", t.encounters[0][0])
    reached = [{"idx": i} for i in range(4)]
    hit = {"highest": {"idx": 3, "phase": "P1", "name": "x", "t": 1.0}, "reached": reached}
    prog_scorer.record_pull(state, "AAA", {"id": 7}, hit, MS)
    prog_scorer.record_pull(state, "AAA", {"id": 8}, {"highest": None, "reached": []}, MS)
    prog_scorer.record_pull(state, "fflogs-map", {"id": 0, "kill": True}, hit, MS)
    trust_records.save_scored(ctx, who, t.doc, t.fight_id, state)
    got = pulls(ctx)
    assert set(got) == {("AAA", 7), ("AAA", 8)} and got["AAA", 7]["checkpoint_idx"] == 3 and got["AAA", 7]["present"] == 1
    assert got["AAA", 8]["checkpoint_idx"] is None and got["AAA", 8]["points_hash"]          # scored: reached nothing
    ctx.db.save_scan("LANN", 900, None, NOW)
    ctx.db.conn.execute("DELETE FROM characters")
    ctx.db.conn.execute("UPDATE character_scans SET unlinked_utc = ?", (iso(NOW - timedelta(days=40)),))
    assert ctx.db.purge_unlinked_progress(NOW - timedelta(days=30)) == 1 and not pulls(ctx)


def test_a_broken_record_never_fails_the_lookup(ctx, monkeypatch):
    monkeypatch.setattr(ctx.db, "save_pulls", lambda *a: 1 / 0)
    trust_records._save(ctx, ann(ctx), [{"report_code": "A"}])


def playing(clock):
    at(clock, ENDED)
    clock["now"] -= timedelta(minutes=30)


def forecasts(ctx):
    return {(r["party_id"], r["discord_id"]): r for r in ctx.db.conn.execute("SELECT * FROM party_forecasts")}


def test_a_started_party_is_recorded_once(ctx, make_run, clock):
    run, pa, pb = two_parties(ctx, make_run)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 5 WHERE fight_id = 1 AND discord_id = '1'")
    char(ctx, 1, confirmed=2)
    snapshot(ctx, run)
    ctx.db.conn.execute("UPDATE player_prog SET prog_index = 9 WHERE fight_id = 1 AND discord_id = '1'")   # too late
    assert trust_records.record_started(ctx) == 0 and not forecasts(ctx)                     # not started
    playing(clock)
    assert trust_records.record_started(ctx) == 1 and trust_records.record_started(ctx) == 0
    got = forecasts(ctx)
    assert set(got) == {(pa, str(i)) for i in range(1, 9)}           # pb plays later
    r = got[pa, "1"]
    assert (r["prog_idx"], r["logs_idx"], r["trust"], r["trust_level"], r["rules"]) == (5, 2, 0.5, "medium", trust.RULES)
    assert r["ready_idx"] < 5 <= r["max_idx"]                                                # grace: may try the claim
    assert r["target_idx"] == ctx.db.party(pa)["target_idx"]


def test_ended_old_and_test_parties_are_not(ctx, make_run, clock):
    run, pa, pb = two_parties(ctx, make_run)
    at(clock, ENDED)
    ctx.db.end_party(pa, ctx.now(), "auto", 120)
    clock["now"] += timedelta(days=2)
    assert trust_records.record_started(ctx) == 0
    playing(clock)
    ctx.db.conn.execute("UPDATE runs SET is_test = 1")
    assert trust_records.record_started(ctx) == 0


def test_a_failure_is_not_tried_every_minute(ctx, make_run, clock, monkeypatch):
    two_parties(ctx, make_run)
    playing(clock)
    monkeypatch.setattr(trust, "placements", lambda *a, **kw: 1 / 0)
    assert trust_records.record_started(ctx) == 0 and len(forecasts(ctx)) == 8
    assert {r["rules"] for r in forecasts(ctx).values()} == {"failed"}
