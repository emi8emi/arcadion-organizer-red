"""Party-end scoring reads only pulls of the file's difficulty: normal-mode pulls of the same encounter don't count."""
from bot import prog_scorer


class Meta:
    def __init__(self, fights):
        self.fights = fights

    def query(self, q, variables):
        return {"reportData": {"report": {"startTime": 0, "fights": self.fights,
                                          "masterData": {"actors": [{"id": 1, "name": "Ann Tank", "type": "Player"}]}}}}


def fight(i, difficulty):
    return {"id": i, "encounterID": 105, "difficulty": difficulty, "friendlyPlayers": [1], "startTime": 0}


def test_only_pulls_of_the_files_difficulty_are_read():
    logs = Meta([fight(1, 100), fight(2, 101)])
    _, fights = prog_scorer.player_pulls(logs, "R", "Ann Tank", 105, difficulty=101)
    assert [f["id"] for f in fights] == [2]


def test_a_file_without_a_difficulty_reads_every_pull():
    logs = Meta([fight(1, 100), fight(2, 101)])
    _, fights = prog_scorer.player_pulls(logs, "R", "Ann Tank", 105)
    assert [f["id"] for f in fights] == [1, 2]


def test_the_scorer_asks_for_the_difficulty():
    assert "difficulty" in prog_scorer.PLAYER_META_QUERY


def test_the_scorer_passes_the_files_difficulty(monkeypatch):
    asked = []

    def pulls(client, code, name, encounter, server=None, difficulty=None):
        asked.append(difficulty)
        return {}, []
    monkeypatch.setattr(prog_scorer, "player_pulls", pulls)
    monkeypatch.setattr(prog_scorer, "check_state", lambda *a: None)
    doc = {"encounter_id": 105, "fflogs": {"difficulty": 101}, "points": []}
    prog_scorer.score_player(None, doc, {"pulls": {}}, "Ann Tank", 105, reports=["R"])
    assert asked == [101]
