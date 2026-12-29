"""Cleanup passes: which cleanup points need counting, and counting the pulls that got past them."""
import shutil
from pathlib import Path

import pytest

from bot import cleanup_passes as cp, prog_map, progscore
from bot.config import DEFAULTS
from conftest import run_async
from test_prog_map import ANN, ScriptedLogs, ann, fpull, full, use_files  # noqa: F401 (full: autouse fixture)

CFG = dict(DEFAULTS)
REPO_POINTS = Path(__file__).resolve().parent.parent / "prog_points"


def scored_count(calls):
    return sum(1 for c in calls if isinstance(c, list))


def do_count(ctx, logs, target, cands, need, known=None, cfg=None):
    ctx.fflogs = logs
    if cfg:
        ctx.cfg.update(cfg)
    return run_async(cp.count(prog_map.CostMeter(logs), ctx, ann(ctx), target, cands, need, known or {}, {}))


def test_proven_by_clear_distance_or_count():
    assert cp.proven(5, 8, 0, None, CFG)                  # 3 checkpoints past it
    assert not cp.proven(5, 7, 0, None, CFG)
    assert cp.proven(5, 6, 1, None, CFG)                  # cleared the fight
    assert cp.proven(5, 6, 0, 3, CFG)
    assert not cp.proven(5, 6, 0, 2, CFG)


def real(ctx, tmp_path, short):
    """The prog point file as shipped (phase conditions included), synced as the only fight."""
    shutil.copy(REPO_POINTS / f"{short}.json", tmp_path / f"{short}.json")
    progscore.sync_fights(ctx.db, tmp_path)
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    return {t.short: t for t in prog_map.load_targets(ctx)}[short]


# The shipped UWU: Nails = 2 (Ifrit, cleanup), Titan Fresh = 4 (phase abs 2), Gaols = 5 (cleanup), Intermission = 8.

def test_to_count_skips_cleanups_far_below_or_above_the_logs(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU").doc
    assert cp.to_count(uwu, 6, 0, CFG) == [5]             # Nails is 4 below: proven by distance
    assert cp.to_count(uwu, 4, 0, CFG) == [2]             # Gaols is above the logs
    assert cp.to_count(uwu, 6, 1, CFG) == []              # cleared
    assert cp.to_count(uwu, None, 0, CFG) == []


def test_a_pull_in_a_later_phase_passes_free(ctx, tmp_path, full):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(i, 1074, 2 + i, 50.0)) for i in range(1, 5)]   # intermission or later
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 3})
    assert len(got[5]) == 3 and scored_count(full[1]) == 0


def test_a_pull_the_character_was_not_in_does_not_count(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(1, 1074, 3, 50.0, players=(5,)))]
    assert do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 3}) == {5: []}


def test_same_phase_pulls_are_scored_furthest_first_and_stop_at_a_fail(ctx, tmp_path, full):
    uwu = real(ctx, tmp_path, "UWU")
    scored, calls = full
    cands = [("R1", 1000, fpull(i, 1074, 2, pct)) for i, pct in ((1, 20.0), (2, 30.0), (3, 40.0), (4, 50.0))]
    scored.update({("R1", 1): 6, ("R1", 2): 6, ("R1", 3): 5, ("R1", 4): 6})
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 3})
    assert sorted(got[5]) == [("R1", 1), ("R1", 2)] and scored_count(calls) == 3


def test_earlier_phase_pulls_are_never_scored(ctx, tmp_path, full):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(1, 1074, 1, 50.0))]       # died in Ifrit: cannot have passed Gaols
    assert do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 3}) == {5: []}
    assert scored_count(full[1]) == 0


def test_a_pull_the_summary_cannot_place_is_scored(ctx, tmp_path, full):
    uwu = use_files(ctx, tmp_path, "UWU")["UWU"]          # the old fixture file: casts only, no phase conditions
    scored, calls = full
    scored[("R1", 1)] = 10                                # past its Gaols (9)
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, [("R1", 1000, fpull(1, 1074, 2, 30.0))], {9: 3})
    assert got == {9: [("R1", 1)]} and scored_count(calls) == 1


def test_scoring_stops_at_the_cap(ctx, tmp_path, full):
    uwu = real(ctx, tmp_path, "UWU")
    scored, calls = full
    cands = [("R1", 1000, fpull(i, 1074, 2, 10.0 * i)) for i in range(1, 5)]
    scored.update({("R1", i): 6 for i in range(1, 5)})
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 3}, cfg={"cleanup_score_cap": 2})
    assert len(got[5]) == 2 and scored_count(calls) == 2


def test_known_pulls_are_not_counted_again(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(i, 1074, 3, 50.0)) for i in (1, 2)]
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {5: 2}, known={5: {("R1", 1)}})
    assert got == {5: [("R1", 2)]}


def test_a_kill_passes_every_cleanup(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(1, 1074, 4, 0.0, kill=True))]
    assert do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {2: 1, 5: 1}) == {2: [("R1", 1)], 5: [("R1", 1)]}


def test_from_state_counts_pulls_past_each_cleanup(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU").doc
    state = {"pulls": {"A#1": {"highest": 1, "kill": False}, "A#2": {"highest": 4, "kill": False},
                       "B#7": {"highest": None, "kill": True}, "C#3": {"highest": 6, "kill": False}}}
    got = cp.from_state(uwu, state)
    assert sorted(got[2]) == [("A", 2), ("B", 7), ("C", 3)]
    assert sorted(got[5]) == [("B", 7), ("C", 3)]


def test_tagging_another_cleanup_changes_what_the_counts_were_made_with(ctx, tmp_path):
    from bot import progpoints
    uwu = real(ctx, tmp_path, "UWU").doc
    retagged = {**uwu, "points": [{**p, "tags": [*p["tags"], "cleanup"]} if p["idx"] == 6 else p for p in uwu["points"]]}
    assert progpoints.fingerprint(retagged) == progpoints.fingerprint(uwu)        # scoring did not change
    assert cp.counted_with(retagged) != cp.counted_with(uwu)


def test_a_pull_known_for_one_cleanup_still_counts_for_another(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [("R1", 1000, fpull(1, 1074, 3, 50.0))]       # past Nails (2) and Gaols (5)
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), uwu, cands, {2: 1, 5: 1}, known={2: {("R1", 1)}})
    assert got == {2: [], 5: [("R1", 1)]}


def test_a_cleanup_before_a_phase_change_is_never_scored(ctx, tmp_path, full):
    tea = real(ctx, tmp_path, "TEA")                      # Limit Cut (2) is followed by P2 Fresh (a phase start)
    scored, calls = full
    scored[("R1", 1)] = 3
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), tea, [("R1", 1000, fpull(1, 1075, 1, 50.0))], {2: 3})
    assert got == {2: []} and scored_count(calls) == 0    # the summary already showed it did not reach P2


def test_player_list_lookups_are_capped(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU")
    cands = [(f"R{i}", 1000 + i, fpull(1, 1074, 3, 50.0, players=(5,))) for i in range(6)]   # other groups' pulls
    logs = ScriptedLogs(actors={f"R{i}": ANN for i in range(6)})
    do_count(ctx, logs, uwu, cands, {5: 3}, cfg={"prog_best_pull_candidates": 2})
    assert len(logs.asked("masterData")) == 2


def test_from_state_skips_the_map_placeholder_pull(ctx, tmp_path):
    uwu = real(ctx, tmp_path, "UWU").doc
    state = {"pulls": {"fflogs-map#0": {"highest": 6, "kill": False}}}   # written by the prog map, not a real pull
    assert cp.from_state(uwu, state) == {}


def test_fru_p2_pulls_are_scored_though_no_p2_point_has_a_phase_condition(ctx, tmp_path, full):
    fru = real(ctx, tmp_path, "FRU")                      # P2 points are casts only: a P2 pull's summary is P1 Fresh
    scored, calls = full
    scored.update({("R1", 1): 6, ("R1", 2): 6})           # both got past Light Rampant (5)
    cands = [("R1", 1000, fpull(i, 1079, 1, 10.0 * i)) for i in (1, 2)]
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), fru, cands, {5: 3})
    assert sorted(got[5]) == [("R1", 1), ("R1", 2)]


def test_a_point_listed_out_of_phase_order_keeps_its_cleanup_scored(ctx, tmp_path, full):
    import json
    doc = json.loads((REPO_POINTS / "DSR.json").read_text())   # swap: P7 Fresh is 12, Wyrmsbreath 2 (P6) is 13
    a, b = doc["points"][12], doc["points"][13]
    doc["points"][12], doc["points"][13] = {**b, "idx": 12}, {**a, "idx": 13}
    assert (doc["points"][12]["phase"], doc["points"][13]["name"]) == ("P7: The Dragon King", "Wyrmsbreath 2")
    (tmp_path / "DSR.json").write_text(json.dumps(doc))
    progscore.sync_fights(ctx.db, tmp_path)
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    dsr = {t.short: t for t in prog_map.load_targets(ctx)}["DSR"]   # Wroth Flames (11, P6)
    scored, calls = full
    scored[("R1", 1)] = 13
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN}), dsr, [("R1", 1000, fpull(1, 1076, 6, 30.0))], {11: 3})
    assert got == {11: [("R1", 1)]}


def test_an_already_scored_pull_is_not_scored_again(ctx, tmp_path, full):
    uwu = real(ctx, tmp_path, "UWU")
    scored, calls = full
    ctx.fflogs = logs = ScriptedLogs(actors={"R1": ANN})
    got = run_async(cp.count(prog_map.CostMeter(logs), ctx, ann(ctx), uwu, [("R1", 1000, fpull(1, 1074, 2, 20.0))],
                             {5: 3}, {}, {}, scored={("R1", 1): 6}))
    assert got == {5: [("R1", 1)]} and scored_count(calls) == 0


TWICE = [("R1", 1000, fpull(1, 1074, 3, 50.0)), ("R2", 3000, fpull(1, 1074, 3, 50.0))]       # one pull, two uploads


def test_the_same_pull_in_another_log_is_not_a_second_pass(ctx, tmp_path):
    cands = TWICE + [("R1", 900_000, fpull(2, 1074, 3, 50.0))]
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN, "R2": ANN}), real(ctx, tmp_path, "UWU"), cands, {5: 3})
    assert len(got[5]) == 2


def test_another_upload_of_a_known_pull_is_not_a_pass(ctx, tmp_path):
    got = do_count(ctx, ScriptedLogs(actors={"R1": ANN, "R2": ANN}), real(ctx, tmp_path, "UWU"), TWICE, {5: 3},
                   known={5: {("R1", 1)}})
    assert got == {5: []}
