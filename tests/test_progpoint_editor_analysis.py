"""tools/progpoint_editor/analysis.py: pure functions over cached pull dicts."""
from bot import progpoints as pp
from tools.progpoint_editor import analysis as an

RAW = {"fflogs": {"encounters": [{"id": 1074, "zone": 59}]}}


def cast(t, src, name, aid, kind="cast"):
    return {"t": t, "src": src, "ability": name, "aid": aid, "type": kind, "dur": 0}


def pull(key, kill, titan_at=100.0, woken=True, landslide=True, ifrit_hp=None, extra_casts=()):
    casts = [cast(titan_at + 40, "Titan", "Rock Throw", 11115)]
    if landslide:
        casts.append(cast(titan_at + 72.5, "Titan", "Landslide", 11121))
    casts += list(extra_casts)
    auras = [{"t": titan_at + 65.5, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "apply"}] if woken else []
    hp = [{"name": "Titan", "max": 100, "add": False, "points": [[titan_at, 100.0], [titan_at + 80, 40.0]]}]
    if ifrit_hp is not None:
        hp.append({"name": "Ifrit", "max": 50, "add": False, "points": [[10.0, 100.0], [50.0, ifrit_hp]]})
    return {"key": key, "kill": kill, "encounterID": 1074, "duration": titan_at + 200, "lastPhase": 5 if kill else 3,
            "fightPercentage": 0 if kill else 60, "phases": [{"id": 1, "t": 0}, {"id": 3, "name": "Titan", "t": titan_at}],
            "casts": sorted(casts, key=lambda c: c["t"]), "auras": auras, "hp": hp}


PULLS = [pull("a#1", True), pull("b#2", True, titan_at=110),
         pull("c#3", False, woken=False, landslide=False), pull("d#4", False, woken=False, landslide=False)]
DOC = pp.load_points({"points": [
    {"name": "Gaols", "conditions": [{"type": "cast", "aid": 11115, "phase": 3}]},
    {"name": "Woken", "conditions": [{"type": "buff", "aura": "Woken", "target": "Titan"}]}]})


def test_score_and_groups_by_kill_and_by_point():
    sc = an.score(DOC, RAW, PULLS)
    assert sc["a#1"] == {0: 140.0, 1: 165.5} and sc["c#3"] == {0: 140.0}
    assert an.groups(PULLS, sc) == {"clears": ["a#1", "b#2"], "wipes": ["c#3", "d#4"]}
    assert an.groups(PULLS, sc, by=1) == {"reached #1": ["a#1", "b#2"], "not #1": ["c#3", "d#4"]}


def test_score_uses_part_points_for_split_fights():
    raw = {"fflogs": {"encounters": [{"id": 1, "zone": 9, "part": "Door"}, {"id": 2, "zone": 9, "part": "Final"}]}}
    doc = pp.load_points({"points": [
        {"phase": "Door", "name": "door", "conditions": [{"type": "cast", "ability": "X"}]},
        {"phase": "Final", "name": "final", "conditions": [{"type": "cast", "ability": "X"}]}]})
    p = {"key": "k#1", "encounterID": 2, "duration": 10, "casts": [cast(5, "Boss", "X", 7)]}
    assert an.score(doc, raw, [p]) == {"k#1": {1: 5}}


def test_point_summary_counts_per_group_and_early_fires():
    early = pull("e#5", False)
    early["auras"][0]["t"] = 120                      # woken before the gaols spawn: fires before point #0
    pulls = PULLS + [early]
    sc = an.score(DOC, RAW, pulls)
    s = an.point_summary(DOC, pulls, sc, an.groups(pulls, sc))
    assert s[0]["hits"] == {"clears": [2, 2], "wipes": [3, 3]}
    assert s[1]["hits"] == {"clears": [2, 2], "wipes": [1, 3]}
    assert s[1]["early"] == 1 and s[1]["min"] == 120 and s[1]["max"] == 175.5


def test_hp_at_picks_enemy_or_biggest_and_none_without_data():
    p = pull("x#1", False, ifrit_hp=8.0)
    assert an.hp_at(p, "ifrit", 60) == 8.0
    assert an.hp_at(p, "Ifrit", 5) is None
    assert an.hp_at(p, None, 150) == 100.0           # Titan has the biggest max
    assert an.hp_at({"key": "y"}, None, 10) is None
    assert an.hp_at(p, "Nobody", 60) is None


def test_cast_table_ranks_a_group_only_cast_first():
    sc = an.score(DOC, RAW, PULLS)
    rows = an.cast_table(PULLS, an.groups(PULLS, sc))
    top = rows[0]
    assert (top["who"], top["name"], top["aid"], top["score"]) == ("Titan", "Landslide", 11121, 1.0)
    assert top["in"] == {"clears": [2, 2], "wipes": [0, 2]}
    rock = next(r for r in rows if r["aid"] == 11115)
    assert rock["score"] == 0.0 and rock["max_per_pull"] == 1


def test_cast_table_occurrence_timing_is_relative_to_phase_and_filters_text():
    extra = [cast(170, "Titan", "Tumult", 11288), cast(175, "Titan", "Tumult", 11288)]
    pulls = [pull("a#1", True, extra_casts=extra), pull("b#2", True, titan_at=110,
                                                          extra_casts=[cast(182, "Titan", "Tumult", 11288)])]
    rows = an.cast_table(pulls, {"all": ["a#1", "b#2"]}, text="tumult")
    assert [r["name"] for r in rows] == ["Tumult"]
    occ = rows[0]["occ"]
    assert occ[0] == {"phase": 3, "nth": 1, "n": 2, "median": 71.0, "spread": 2.0}
    assert occ[1]["nth"] == 2 and occ[1]["n"] == 1 and rows[0]["max_per_pull"] == 2


def test_aura_table_counts_targets_separately():
    p = pull("a#1", True)
    p["auras"].append({"t": 20, "aura": "Woken", "aid": 1001529, "target": "Garuda", "kind": "apply"})
    rows = an.aura_table([p], {"all": ["a#1"]})
    assert sorted(r["who"] for r in rows) == ["Garuda", "Titan"]
    assert all(r["type"] == "buff" for r in rows)


def test_condition_for_round_trips_through_condition_time():
    extra = [cast(170, "Titan", "Tumult", 11288), cast(175, "Titan", "Tumult", 11288)]
    pulls = [pull("a#1", True, extra_casts=extra)]
    for row in an.cast_table(pulls, {"all": ["a#1"]}) + an.aura_table(pulls, {"all": ["a#1"]}):
        for o in row["occ"]:
            c = pp.normalize_condition(an.condition_for(row, o))
            phase_t = next(ph["t"] for ph in pulls[0]["phases"] if ph["id"] == o["phase"])
            assert pp.condition_time(c, pulls[0]) == phase_t + o["median"]


def test_pull_without_phases_or_events_is_harmless():
    bare = {"key": "z#1", "kill": False, "duration": 10}
    sc = an.score(DOC, RAW, [bare])
    assert sc == {"z#1": {}}
    assert an.cast_table([bare], {"all": ["z#1"]}) == [] and an.aura_table([bare], {"all": ["z#1"]}) == []
    assert an.point_summary(DOC, [bare], sc, {"all": ["z#1"]})[0]["hits"] == {"all": [0, 1]}


def helper_pull(key, helper_name):
    """The invisible helper (game id 6358) carries a different leftover name in each report; the boss casts the same
    ability too."""
    casts = [{**cast(10, "Bahamut Prime", "Megaflare", 9953), "gid": 8168},
             {**cast(20, helper_name, "Megaflare", 9953), "gid": 6358},
             {**cast(30, helper_name, "Exaflare", 9968), "gid": 6358}]
    return {"key": key, "kill": True, "duration": 100, "phases": [{"id": 1, "t": 0}], "casts": casts}


def test_casters_whose_name_varies_between_reports_are_one_helper_row_without_a_source():
    pulls = [helper_pull("a#1", "Alexander"), helper_pull("b#2", "Genbu"), helper_pull("c#3", "Bahamut Prime")]
    assert an.vague_casters(pulls) == {6358}
    rows = an.cast_table(pulls, {"clears": ["a#1", "b#2", "c#3"]})
    by = {(r["who"], r["name"]): r for r in rows}
    assert set(by) == {("Bahamut Prime", "Megaflare"), ("helper", "Megaflare"), ("helper", "Exaflare")}
    helper_mf = by[("helper", "Megaflare")]
    assert helper_mf["in"]["clears"] == [3, 3] and helper_mf["vague"] is True
    assert helper_mf["occ"][0]["nth"] == 2                  # counted among every caster, as the scorer will
    cond = an.condition_for(helper_mf, helper_mf["occ"][0])
    assert cond["source"] is None and cond["nth"] == 2
    times = [pp.condition_time(pp.load_points({"points": [{"name": "x", "conditions": [cond]}]})["points"][0]
                               ["conditions"][0], p) for p in pulls]
    assert times == [20, 20, 20]
    assert by[("Bahamut Prime", "Megaflare")]["vague"] is False


def test_pulls_cached_before_game_ids_still_group_by_name():
    rows = an.cast_table(PULLS, an.groups(PULLS, an.score(DOC, RAW, PULLS)))
    assert {r["who"] for r in rows} == {"Titan"} and all(r["vague"] is False for r in rows)


def boss_pull(key, phases, hp):
    return {"key": key, "kill": False, "duration": 300, "phases": phases, "casts": [],
            "hp": [{"name": n, "max": 1, "add": False, "points": pts} for n, pts in hp]}


def test_a_pull_that_reached_the_next_boss_with_only_one_phase_has_no_phase_data():
    twin_dies = ("Twintania", [[1.0, 100.0], [155.0, 0.0]])
    nael = ("Nael Deus Darnus", [[178.0, 100.0], [243.0, 61.0]])
    assert an.phases_missing(boss_pull("x#1", [{"id": 1, "t": 0}], [twin_dies, nael])) is True
    # the same pull with FFLogs' phases, a real P1 wipe at the transition, and two bosses at once are fine
    assert an.phases_missing(boss_pull("x#2", [{"id": 1, "t": 0}, {"id": 2, "t": 170}], [twin_dies, nael])) is False
    assert an.phases_missing(boss_pull("x#3", [{"id": 1, "t": 0}], [twin_dies])) is False
    assert an.phases_missing(boss_pull("x#4", [{"id": 1, "t": 0}], [("A", [[0.0, 100.0], [60.0, 0.0]]),
                                                                    ("B", [[0.0, 100.0], [90.0, 0.0]])])) is False


def wyrm_pull(key, first, second):
    """DSR-like: one ability name, two ids (the game picks one per cast)."""
    p = pull(key, True)
    p["casts"] = [cast(200.0, "Hraesvelgr", "Great Wyrmsbreath", first, "begincast"),
                  cast(320.0, "Hraesvelgr", "Great Wyrmsbreath", second, "begincast")]
    return p


WYRMS = [wyrm_pull("a#1", 27957, 27957), wyrm_pull("b#2", 27956, 27957)]


def test_by_default_each_ability_id_is_its_own_row():
    rows = an.cast_table(WYRMS, {"all": ["a#1", "b#2"]})
    assert sorted(r["aid"] for r in rows) == [27956, 27957]


def test_merged_variants_are_one_row_counted_by_name():
    rows = an.cast_table(WYRMS, {"all": ["a#1", "b#2"]}, merge=True)
    assert len(rows) == 1
    r = rows[0]
    assert r["aid"] is None and r["aids"] == [27956, 27957]
    assert [(o["nth"], o["n"]) for o in r["occ"]] == [(1, 2), (2, 2)]       # every pull has a #1 and a #2
    c = an.condition_for(r, r["occ"][1])
    assert c["ability"] == "Great Wyrmsbreath" and c["aid"] is None and c["nth"] == 2
    assert all(pp.condition_time(pp.normalize_condition(c), p) == 320.0 for p in WYRMS)


def test_merged_auras_are_one_row_too():
    p = pull("a#1", True)
    p["auras"] = [{"t": 1.0, "aura": "Woken", "aid": 1, "target": "Titan", "kind": "apply"},
                  {"t": 2.0, "aura": "Woken", "aid": 2, "target": "Titan", "kind": "apply"}]
    assert len(an.aura_table([p], {"all": ["a#1"]})) == 2
    assert len(an.aura_table([p], {"all": ["a#1"]}, merge=True)) == 1


def test_party_debuffs_are_rows_on_the_party_and_make_party_conditions():
    p = pull("a#1", True)
    p["party_auras"] = [{"t": 30.0, "aura": "Critical Error", "aid": 3527, "target": "party", "kind": "apply",
                         "players": 8}]
    rows = an.aura_table([p], {"all": ["a#1"]})
    row = next(r for r in rows if r["name"] == "Critical Error")
    assert row["who"] == "party" and row["party"] is True
    assert not any(r["party"] for r in rows if r["name"] != "Critical Error")
    cond = an.condition_for(row, row["occ"][0])
    assert cond["party"] is True and cond["target"] is None
    assert pp.condition_time(pp.normalize_condition(cond), p) == 30.0
