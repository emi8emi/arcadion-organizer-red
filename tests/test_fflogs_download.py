"""bot/fflogs_api.build_fight / prog_scorer.build_pull: what one pull's download asks FFLogs for and keeps."""
from bot import fflogs_api, prog_scorer

T0 = 1_000_000
META = {"startTime": 0, "masterData": {
    "actors": [{"id": 1, "name": "Emi Lune", "type": "Player"}, {"id": 2, "name": "Titan", "type": "NPC"},
               {"id": 3, "name": "Granite Gaol", "type": "NPC"}, {"id": 4, "name": "Eos", "type": "Pet"}],
    "abilities": [{"gameID": 11121, "name": "Landslide"}, {"gameID": 1001529, "name": "Woken"},
                  {"gameID": 1001221, "name": "Chain Stratagem"}, {"gameID": 1000189, "name": "Bio II"}]}}
FIGHT = {"id": 9, "name": "The Ultima Weapon", "startTime": T0, "endTime": T0 + 100_000, "kill": False,
         "encounterID": 1074}


class FakeClient:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def query(self, graphql, variables):
        self.calls.append(dict(variables))
        if "phaseTransitions" in graphql:
            return {"reportData": {"report": {"phases": [], "fights": []}}}
        key = (variables["dt"], variables["host"])
        return {"reportData": {"report": {"events": {"data": self.pages.get(key, []), "nextPageTimestamp": None}}}}

    def call(self, dt):
        return next(c for c in self.calls if c.get("dt") == dt)


def ev(t, **kw):
    return {"timestamp": T0 + int(t * 1000), **kw}


def test_hp_events_ask_for_resources_and_build_a_series():
    c = FakeClient({("DamageDone", "Friendlies"): [
        ev(10, type="damage", sourceID=1, targetID=2, targetResources={"hitPoints": 500, "maxHitPoints": 1000})]})
    d = fflogs_api.build_fight(c, "CODE", META, FIGHT)
    assert d["hp"][0]["name"] == "Titan" and d["hp"][0]["points"] == [[10.0, 50.0]]
    assert c.call("DamageDone")["res"] is True
    assert c.call("Casts")["res"] is False


def test_auras_keep_enemy_sourced_and_drop_player_sourced():
    c = FakeClient({
        ("Buffs", "Enemies"): [ev(65, type="applybuff", sourceID=-1, targetID=2, abilityGameID=1001529),
                               ev(80, type="removebuff", sourceID=2, targetID=2, abilityGameID=1001529),
                               ev(81, type="refreshbuff", sourceID=2, targetID=2, abilityGameID=1001529)],
        ("Debuffs", "Enemies"): [ev(5, type="applydebuff", sourceID=1, targetID=2, abilityGameID=1001221),
                                 ev(6, type="applydebuff", sourceID=4, targetID=2, abilityGameID=1000189)]})
    d = fflogs_api.build_fight(c, "CODE", META, FIGHT, need_casts=False, need_hp=False, need_auras=True)
    assert d["auras"] == [{"t": 65.0, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "apply"},
                          {"t": 80.0, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "remove"}]


def test_deaths_are_friendly_deaths_with_names():
    c = FakeClient({("Deaths", "Friendlies"): [ev(42.5, type="death", targetID=1), ev(43, type="other", targetID=1)]})
    d = fflogs_api.build_fight(c, "CODE", META, FIGHT, need_casts=False, need_hp=False, need_deaths=True)
    assert d["deaths"] == [{"t": 42.5, "name": "Emi Lune"}]


def test_small_enemies_are_flagged_as_adds_when_all_enemies_are_kept():
    c = FakeClient({("DamageDone", "Friendlies"): [
        ev(1, type="damage", targetID=2, targetResources={"hitPoints": 900, "maxHitPoints": 1000}),
        ev(2, type="damage", targetID=3, targetResources={"hitPoints": 10, "maxHitPoints": 20})]})
    d = fflogs_api.build_fight(c, "CODE", META, FIGHT, need_casts=False, all_enemies=True)
    assert {s["name"]: s["add"] for s in d["hp"]} == {"Titan": False, "Granite Gaol": True}


def test_nothing_extra_is_downloaded_when_not_needed():
    c = FakeClient({})
    d = prog_scorer.build_pull(c, "CODE", META, FIGHT, {"casts": True, "hp": False, "phases": False, "auras": False})
    assert [x["dt"] for x in c.calls] == ["Casts"]
    assert "auras" not in d and "deaths" not in d


def test_casts_keep_the_casters_game_id_and_the_actor_query_asks_for_it():
    meta = {**META, "masterData": {**META["masterData"], "actors": META["masterData"]["actors"] + [
        {"id": 5, "name": "Alexander", "type": "NPC", "gameID": 6358}]}}
    c = FakeClient({("Casts", "Enemies"): [ev(12, type="cast", sourceID=5, abilityGameID=11121),
                                           ev(13, type="cast", sourceID=2, abilityGameID=11121)]})
    d = fflogs_api.build_fight(c, "CODE", meta, FIGHT)
    assert [(x["src"], x.get("gid")) for x in d["casts"]] == [("Alexander", 6358), ("Titan", None)]
    assert "gameID" in fflogs_api.META_QUERY.split("actors")[1].split("}")[0]
