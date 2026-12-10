"""tools/progpoint_editor/files.py: saving prog point files without losing what the editor does not edit."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from bot import progpoints as pp
from tools.progpoint_editor import files

NOW = datetime(2026, 12, 7, 12, 30, tzinfo=timezone.utc)
RAW = {"version": 1, "encounter": "UWU", "display_name": "Ultima Weapon (Ultimate)", "encounter_id": 1074,
       "encounter_name": "The Ultima Weapon", "fflogs": {"encounters": [{"id": 1074, "zone": 59}], "difficulty": 0},
       "points": [{"phase": "Garuda", "name": "Fresh", "mode": "all", "tags": [], "idx": 0,
                   "conditions": [{"type": "cast", "aid": 11091, "kind": "begincast"}]}]}


def edited(points, **kw):
    return {"encounter": "UWU", "encounter_id": 1074, "encounter_name": "The Ultima Weapon", "points": points,
            "tag_rules": {}, **kw}


def point(name, ability, idx=99, **kw):
    return {"phase": "Ifrit", "name": name, "mode": "all", "tags": [], "idx": idx,
            "conditions": [{"type": "cast", "ability": ability}], **kw}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "UWU.json"
    p.write_text(json.dumps(RAW, indent=2) + "\n", encoding="utf-8")
    return p


def test_save_keeps_fflogs_and_display_name_and_renumbers_idx(path, tmp_path):
    files.save_points(path, edited([point("Nails", "Infernal Surge", 7), point("Enrage", "Flaming Crush", 3)]),
                      tmp_path / "bk", NOW)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["fflogs"] == RAW["fflogs"] and doc["display_name"] == RAW["display_name"]
    assert list(doc)[:6] == ["version", "encounter", "display_name", "encounter_id", "encounter_name", "fflogs"]
    assert [(p["name"], p["idx"]) for p in doc["points"]] == [("Nails", 0), ("Enrage", 1)]
    assert list(doc["points"][0]) == ["phase", "name", "mode", "conditions", "tags", "idx"]
    assert doc["points"][0]["conditions"][0] == pp.normalize_condition({"type": "cast", "ability": "Infernal Surge"})


def test_save_writes_two_space_json_with_unicode_and_newline(path, tmp_path):
    files.save_points(path, edited([point("Nails", "イフリート：炎獄の楔召喚")]), tmp_path / "bk", NOW)
    text = path.read_text(encoding="utf-8")
    assert "イフリート" in text and text.endswith("}\n") and text.startswith('{\n  "version": 1,')


def test_save_backs_up_previous_file(path, tmp_path):
    before = path.read_text(encoding="utf-8")
    files.save_points(path, edited([point("Nails", "X")]), tmp_path / "bk", NOW)
    backups = list((tmp_path / "bk").iterdir())
    assert [b.name for b in backups] == ["UWU-20261207T123000.json"]
    assert backups[0].read_text(encoding="utf-8") == before


def test_invalid_points_write_nothing(path, tmp_path):
    before = path.read_text(encoding="utf-8")
    bad = point("Broken", "X")
    bad["conditions"] = [{"type": "buff", "kind": "stack", "aura": "Woken"}]
    with pytest.raises(pp.ProgPointError):
        files.save_points(path, edited([bad]), tmp_path / "bk", NOW)
    assert path.read_text(encoding="utf-8") == before
    assert not (tmp_path / "bk").exists()


def test_tag_rules_are_written_only_when_set(path, tmp_path):
    files.save_points(path, edited([point("Nails", "X", tags=["cleanup"])], tag_rules={"cleanup": {"min": 4, "of": 6}}),
                      tmp_path / "bk", NOW)
    assert json.loads(path.read_text())["tag_rules"] == {"cleanup": {"min": 4, "of": 6}}
    files.save_points(path, edited([point("Nails", "X")]), tmp_path / "bk", NOW)
    assert "tag_rules" not in json.loads(path.read_text())


def test_saving_a_real_file_unchanged_gives_the_same_text(tmp_path):
    real = Path(__file__).resolve().parent.parent / "prog_points" / "UWU.json"
    copy = tmp_path / "UWU.json"
    copy.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    raw = files.load_raw(copy)
    files.save_points(copy, {k: raw.get(k) for k in ("encounter", "encounter_id", "encounter_name", "points",
                                                     "tag_rules")}, tmp_path / "bk", NOW)
    assert copy.read_text(encoding="utf-8") == real.read_text(encoding="utf-8")


def test_save_keeps_a_gate_and_drops_an_empty_one(path, tmp_path):
    gate = {"name": "Titan woken", "conditions": [{"type": "buff", "aura": "Woken", "target": "Titan"}]}
    files.save_points(path, edited([point("Gaols", "Rock Throw", gate=gate), point("Enrage", "Flaming Crush", gate=None)]),
                      tmp_path / "bk", NOW)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["points"][0]["gate"] == {"name": "Titan woken", "mode": "all", "conditions": [
        {"type": "buff", "aura": "Woken", "aid": None, "target": "Titan", "kind": "apply", "nth": 1, "phase": None}]}
    assert "gate" not in doc["points"][1]
