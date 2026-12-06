"""Scores in the export: neutral by default, provisional reliability, and never part of the fingerprint."""
from bot import scores
from bot.solver_io import build_signups, fingerprint
from bot import party_edit
from conftest import run_async
from test_handlers import SLOT, fill_one_party
from test_party_actions import approved


def exported(ctx, run):
    data = build_signups(ctx.db, run, ctx.cfg)[0]
    return data, {p["id"]: p["scores"] for p in data["players"]}


def test_a_player_without_history_is_neutral(ctx, make_run):
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT)
    _, got = exported(ctx, run)
    assert set(got) and all(v == {"reliability": 0.5, "consistency": 0.5, "skill": 0.5, "verified_prog": None,
                                  "ready_prog": 0, "max_prog": 0, "drop_checkpoints": 0} for v in got.values())     # no logs: claim stands


def test_reliability_rises_with_parties_played_and_falls_with_no_shows():
    assert scores.reliability(0, 0) == 0.5
    assert scores.reliability(4, 0) > scores.reliability(1, 0) > 0.5
    assert scores.reliability(0, 1) < 0.4                 # one no-show and no history is below the solver's line
    assert scores.reliability(10, 1) > 0.8                # one miss among many parties barely matters


def test_no_shows_and_parties_played_come_from_the_history(ctx, make_run, clock):
    run, party_id, thread, chan = approved(ctx, make_run)
    slot = ctx.db.party(party_id)["slot_id"]
    ctx.db.conn.execute("INSERT INTO play_log (slot_id, discord_id, minutes) VALUES (?, '1', 90)", (slot,))
    result, ids, _ = run_async(party_edit.apply(ctx, 100, slot, [
        {"op": "remove", "party": party_id, "player": "8", "reason": {"code": "no_show", "text": ""}},
        {"op": "remove", "party": party_id, "player": "7", "reason": {"code": "cant_make_it", "text": ""}}], 500))
    assert not result.errors
    got = scores.for_players(ctx.db, ["1", "7", "8"])
    assert got["1"]["reliability"] == scores.reliability(1, 0)
    assert got["8"]["reliability"] == scores.reliability(0, 1) < 0.4
    assert got["7"]["reliability"] == 0.5                       # "can't make it" is not counted (yet)


def test_scores_never_change_the_fingerprint(ctx, make_run):
    run = make_run(status="closed")
    fill_one_party(ctx, run, SLOT)
    data, _ = exported(ctx, run)
    before = fingerprint(data)
    for p in data["players"]:
        p["scores"] = {"reliability": 0.1, "consistency": 0.9, "skill": 0.2}
    assert fingerprint(data) == before
    data["players"][0]["helper"] = not data["players"][0]["helper"]            # a helper change does
    assert fingerprint(data) != before
    data["players"][0]["helper"] = not data["players"][0]["helper"]
    data["players"][0]["needs_support"] = {"helpers": 1, "required": False}    # and so does a support need
    assert fingerprint(data) != before
