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


PARTY_PULL = {"duration": 300, "phases": [{"id": 1, "t": 0}, {"id": 2, "t": 100}], "auras": [],
              "party_auras": [{"t": 30, "aura": "Critical Error", "aid": 3527, "target": "party", "kind": "apply"},
                              {"t": 130, "aura": "Critical Error", "aid": 3527, "target": "party", "kind": "apply"}]}


def test_party_buff_condition_reads_the_party_debuff_waves():
    c = pp.normalize_condition({"type": "buff", "aura": "Critical Error", "party": True, "target": "ignored"})
    assert c["party"] is True and c["target"] is None
    assert pp.condition_time(c, PARTY_PULL) == 30
    assert pp.condition_time({**c, "nth": 2}, PARTY_PULL) == 130
    assert pp.condition_time({**c, "phase": 2}, PARTY_PULL) == 130
    enemy = pp.normalize_condition({"type": "buff", "aura": "Critical Error"})
    assert "party" not in enemy                                   # unchanged shape (and fingerprint) for enemy auras
    assert pp.condition_time(enemy, PARTY_PULL) is None           # enemy auras never look at the party's


def test_party_buff_needs_party_auras_only():
    doc = pp.load_points({"points": [{"name": "Error", "conditions": [
        {"type": "buff", "aura": "Critical Error", "party": True}]}]})
    assert pp.needs(doc)["party_auras"] is True and pp.needs(doc)["auras"] is False
    both = pp.load_points({"points": [{"name": "x", "conditions": [{"type": "buff", "aura": "Woken"}]}]})
    assert pp.needs(both)["party_auras"] is False and pp.needs(both)["auras"] is True


def test_fingerprint_of_existing_files_is_unchanged():
    doc = pp.load_points(str(ROOT / "tests" / "fixtures" / "real_prog_points" / "UWU.json"))   # frozen copy of the real file
    assert pp.needs(doc)["auras"] is True                     # Gaols: Woken on Titan
    assert pp.fingerprint(doc) == "27c8ce75caeaade4"


# ---------------------------------------------------------------- gates (fight puzzles)
# UCoB-like: Bahamut must leave P3 below 60% or P5 enrages. The gate sits on the first P5 point.
GATED = {"points": [
    {"name": "P3 start", "conditions": [{"type": "phase", "id": 3}]},
    {"name": "P4 start", "conditions": [{"type": "phase", "id": 4}]},
    {"name": "P5 start", "conditions": [{"type": "phase", "id": 5}],
     "gate": {"name": "Bahamut pushed", "conditions": [{"type": "hp", "enemy": "Bahamut Prime", "lte": 60, "phase": 3}]}},
    {"name": "P5 enrage", "conditions": [{"type": "time", "gte": 30, "since_phase": 5}]}]}


def ucob_pull(bahamut):
    """Phases 3, 4, 5 at 0/100/200 s; Bahamut's HP samples are (t, pct)."""
    return {"duration": 260, "phases": [{"id": 3, "t": 0}, {"id": 4, "t": 100}, {"id": 5, "t": 200}],
            "hp": [{"name": "Bahamut Prime", "max": 100, "points": bahamut}]}


def test_hp_condition_can_be_limited_to_a_phase():
    c = pp.normalize_condition({"type": "hp", "enemy": "Bahamut Prime", "lte": 60, "phase": 3})
    assert c["phase"] == 3
    assert pp.condition_time(c, ucob_pull([(10, 80), (90, 55)])) == 90
    assert pp.condition_time(c, ucob_pull([(10, 80), (150, 55)])) is None       # only dropped in P4
    assert pp.condition_time({**c, "phase": None}, ucob_pull([(10, 80), (150, 55)])) == 150


def test_an_hp_condition_without_a_phase_keeps_its_old_shape():
    """Existing files' fingerprints must not change, or every stored score would be redone."""
    assert pp.normalize_condition({"type": "hp", "lte": 10}) == {"type": "hp", "enemy": None, "lte": 10.0}


def test_a_gate_never_changes_the_score():
    doc = pp.load_points(GATED)
    unsolved = pp.evaluate(doc, ucob_pull([(10, 80), (90, 70)]))
    solved = pp.evaluate(doc, ucob_pull([(10, 80), (90, 50)]))
    assert unsolved["highest"]["idx"] == solved["highest"]["idx"] == 3
    assert [r["idx"] for r in unsolved["reached"]] == [r["idx"] for r in solved["reached"]]


def test_a_pull_past_a_gate_it_did_not_solve_lists_it_as_unsolved():
    doc = pp.load_points(GATED)
    assert pp.evaluate(doc, ucob_pull([(90, 70)]))["unsolved"] == [{"idx": 2, "name": "Bahamut pushed"}]
    assert pp.evaluate(doc, ucob_pull([(90, 50)]))["unsolved"] == []
    early = {**ucob_pull([(90, 70)]), "phases": [{"id": 3, "t": 0}, {"id": 4, "t": 100}], "duration": 150}
    assert pp.evaluate(doc, early)["unsolved"] == []              # never got to P5: nothing to flag


def test_gates_are_not_part_of_the_fingerprint_and_their_data_is_downloaded():
    plain = pp.load_points({"points": [{**p, "gate": None} for p in GATED["points"]]})
    doc = pp.load_points(GATED)
    assert pp.fingerprint(doc) == pp.fingerprint(plain)
    assert pp.needs(doc)["hp"] is True and pp.needs(plain)["hp"] is False
    assert doc["points"][2]["gate"] == {"name": "Bahamut pushed", "mode": "all", "conditions": [
        {"type": "hp", "enemy": "Bahamut Prime", "lte": 60.0, "phase": 3}]}
    assert doc["points"][0]["gate"] is None


def test_a_gate_needs_conditions_and_gets_a_default_name():
    with pytest.raises(pp.ProgPointError):
        pp.load_points({"points": [{"name": "x", "conditions": [{"type": "kill"}], "gate": {"conditions": []}}]})
    doc = pp.load_points({"points": [{"name": "Ultima", "conditions": [{"type": "kill"}],
                                      "gate": {"conditions": [{"type": "kill"}], "mode": "any"}}]})
    assert doc["points"][0]["gate"]["name"] == "Puzzle before Ultima"
    assert doc["points"][0]["gate"]["mode"] == "any"


def test_an_hp_condition_reads_every_enemy_of_that_name_in_its_phase():
    """UCoB: Bahamut Prime is fought in P3 and again in P5 (another actor); the P5 one is the one that counts."""
    cond = {"type": "hp", "enemy": "Bahamut Prime", "lte": 20.0, "phase": 5}
    pull = {"duration": 300.0, "phases": [{"id": 3, "t": 0.0}, {"id": 5, "t": 150.0}],
            "hp": [{"name": "Bahamut Prime", "max": 1, "points": [[10.0, 30.0], [100.0, 25.0]]},
                   {"name": "Bahamut Prime", "max": 1, "points": [[160.0, 60.0], [200.0, 15.0]]}]}
    assert pp.condition_time(cond, pull) == 200.0
