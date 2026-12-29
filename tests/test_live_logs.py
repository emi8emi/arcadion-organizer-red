"""A live log lists the pull that is still going: it is left for a later read instead of being kept half scored."""
import time

from bot import prog_map, prog_scorer
from conftest import run_async


class Report:
    def __init__(self, fights):
        self.fights = fights

    def query(self, q, v):
        return {"reportData": {"report": {
            "startTime": time.time() * 1000 - 3_600_000, "fights": self.fights,
            "masterData": {"actors": [{"id": 1, "name": "Ann", "type": "Player"}], "abilities": []}}}}


def pull(i, minutes_ago, going):
    return {"id": i, "encounterID": 1074, "startTime": 3_600_000 - minutes_ago * 60_000, "endTime": 3_600_000,
            "inProgress": going, "friendlyPlayers": [1]}


def test_a_pull_still_going_is_not_scored():
    _, fights = prog_scorer.player_pulls(Report([pull(1, 20, False), pull(2, 5, True)]), "R", "Ann", 1074)
    assert [f["id"] for f in fights] == [1]


def test_a_pull_whose_upload_was_cut_off_is_scored_as_far_as_it_goes():
    _, fights = prog_scorer.player_pulls(Report([pull(1, 45, True)]), "R", "Ann", 1074)
    assert [f["id"] for f in fights] == [1]


def test_the_prog_map_leaves_a_pull_still_going_out():
    start = time.time() * 1000 - 3_600_000

    class Meter:
        async def query(self, q, v):
            assert "inProgress" in q
            return {"reportData": {"r0": {"fights": [pull(1, 20, False), pull(2, 5, True)]}}}
    out = run_async(prog_map._read_chunk(Meter(), [("R", start, 1)]))
    assert [f["id"] for f in out["R"][1]] == [1]
