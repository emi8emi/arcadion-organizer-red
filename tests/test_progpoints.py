"""bot/progpoints.py: the prog point file format and evaluation (the parts the other tests don't cover)."""
from pathlib import Path

import pytest

from bot import progpoints as pp

ROOT = Path(__file__).resolve().parent.parent

PULL = {"duration": 300, "phases": [{"id": 1, "t": 0}, {"id": 3, "t": 100}],
        "auras": [{"t": 50, "aura": "Woken", "aid": 1001529, "target": "Garuda", "kind": "apply"},
                  {"t": 165, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "apply"},
                  {"t": 170, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "remove"}]}


def test_buff_condition_matches_target_and_kind():
    c = pp.normalize_condition({"type": "buff", "aid": 1001529, "target": "titan"})
    assert c == {"type": "buff", "aura": None, "aid": 1001529, "target": "titan", "kind": "apply", "nth": 1,
                 "phase": None}
    assert pp.condition_time(c, PULL) == 165
    assert pp.condition_time({**c, "kind": "remove"}, PULL) == 170


def test_buff_condition_counts_nth_inside_its_phase():
    c = pp.normalize_condition({"type": "buff", "aura": "Woken", "phase": 3})
    assert pp.condition_time(c, PULL) == 165
    assert pp.condition_time({**c, "nth": 2}, PULL) is None      # the remove does not count as an apply
    assert pp.condition_time({**c, "phase": None, "nth": 2}, PULL) == 165


def test_buff_needs_auras_and_a_pull_without_auras_never_fires():
    doc = pp.load_points({"points": [{"name": "Titan woken", "conditions": [{"type": "buff", "aura": "Woken"}]}]})
    assert pp.needs(doc)["auras"] is True
    assert pp.needs(doc)["phases"] is False
    assert pp.evaluate(doc, {"duration": 10})["highest"] is None
    scoped = pp.load_points({"points": [{"conditions": [{"type": "buff", "aura": "Woken", "phase": 3}]}]})
    assert pp.needs(scoped)["phases"] is True


@pytest.mark.parametrize("bad", [{"type": "buff"}, {"type": "buff", "aura": "Woken", "kind": "stack"},
                                 {"type": "buff", "aura": "x", "nth": 0}])
def test_bad_buff_conditions_are_rejected(bad):
    with pytest.raises(pp.ProgPointError):
        pp.normalize_condition(bad)


def test_fingerprint_of_existing_files_is_unchanged():
    doc = pp.load_points(str(ROOT / "prog_points" / "UWU.json"))
    assert pp.needs(doc)["auras"] is True                     # Gaols: Woken on Titan
    assert pp.fingerprint(doc) == "27c8ce75caeaade4"
