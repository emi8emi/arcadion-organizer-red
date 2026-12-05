"""The FFLogs prog map: fight targets from the prog point files, and the checkpoint a pull reached."""
import shutil

import pytest

from bot import prog_map, progscore
from bot.config import ROOT


def use_files(ctx, tmp_path, *names):
    """Sync only these real prog point files, and point the config at them."""
    for n in names:
        shutil.copy(ROOT / "prog_points" / f"{n}.json", tmp_path / f"{n}.json")
    progscore.sync_fights(ctx.db, tmp_path)
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    return {t.short: t for t in prog_map.load_targets(ctx)}


def pull(abs_idx=0, pct=100.0, kill=False, enc=1075, dur=300.0):
    return {"id": 1, "encounterID": enc, "kill": kill, "startTime": 0, "endTime": dur * 1000,
            "lastPhase": abs_idx + 1, "lastPhaseAsAbsoluteIndex": abs_idx, "fightPercentage": pct}


@pytest.fixture
def targets(ctx, tmp_path):
    return use_files(ctx, tmp_path, "UWU", "TEA", "M9S", "M12S")


def test_targets_come_from_prog_point_files(targets):
    assert set(targets) == {"UWU", "TEA", "M9S", "M12S"}
    uwu, m12 = targets["UWU"], targets["M12S"]
    assert uwu.encounters == [(1074, 59, None), (1061, 43, None), (1048, 30, None), (1042, 23, None)]
    assert uwu.difficulty == 0 and uwu.cast_based and uwu.zones == {59, 43, 30, 23}
    assert m12.difficulty == 101 and m12.final_encounters == {105} and not m12.cast_based
    assert uwu.final_encounters == {1074, 1061, 1048, 1042}


def test_a_fight_without_an_fflogs_block_is_not_a_target(ctx, tmp_path):
    import json
    doc = json.loads((ROOT / "prog_points" / "M9S.json").read_text())
    del doc["fflogs"]
    (tmp_path / "M9S.json").write_text(json.dumps(doc))
    progscore.sync_fights(ctx.db, tmp_path)
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    assert [t.short for t in prog_map.load_targets(ctx)] == []


def test_tea_intermission_is_reached_by_absolute_index(targets):
    tea = targets["TEA"]
    names = {p["idx"]: p["phase"] for p in tea.doc["points"]}
    assert names[prog_map.summary_checkpoint(tea, pull(abs_idx=1))] == "Intermission: Limit Cut"
    assert prog_map.summary_checkpoint(tea, pull(abs_idx=0)) == 0
    assert prog_map.summary_checkpoint(tea, pull(abs_idx=5, pct=3.0)) == 5
    assert prog_map.summary_checkpoint(tea, pull(abs_idx=5, pct=0.0, kill=True)) == prog_map.clear_idx(tea)


def test_savage_boss_hp_points(targets):
    m9 = targets["M9S"]
    assert prog_map.summary_checkpoint(m9, pull(pct=40.0, enc=101)) == 2
    assert prog_map.summary_checkpoint(m9, pull(pct=80.0, enc=101)) == 0
    assert prog_map.summary_checkpoint(m9, pull(pct=0.0, kill=True, enc=101)) == prog_map.clear_idx(m9)


def test_m12s_parts(targets):
    m12 = targets["M12S"]
    assert prog_map.summary_checkpoint(m12, pull(pct=60.0, enc=105)) == 5         # Lindwurm II below 75 %
    assert prog_map.summary_checkpoint(m12, pull(pct=20.0, enc=104)) == 3         # the door below 25 %
    assert prog_map.summary_checkpoint(m12, pull(pct=0.0, kill=True, enc=104)) == 3   # a door kill is not a clear
    assert prog_map.summary_checkpoint(m12, pull(pct=0.0, kill=True, enc=105)) == prog_map.clear_idx(m12)


def test_rank_key_prefers_later_phase_then_lower_percent():
    pulls = [pull(abs_idx=2, pct=10.0), pull(abs_idx=3, pct=90.0), pull(abs_idx=3, pct=40.0), pull(abs_idx=1)]
    best = sorted(pulls, key=prog_map.rank_key, reverse=True)
    assert [(p["lastPhaseAsAbsoluteIndex"], p["fightPercentage"]) for p in best] == [(3, 40.0), (3, 90.0), (2, 10.0), (1, 100.0)]
