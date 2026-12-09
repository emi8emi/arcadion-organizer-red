"""tools/progpoint_editor/server.py: the local JSON API, run on a free port with fake FFLogs functions."""
import json
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from bot.fflogs_api import FFLogsError

from tools.progpoint_editor import logs, server

ROOT = Path(__file__).resolve().parent.parent


def pull(key, kill, titan=True):
    casts = [{"t": 10.0, "src": "Titan", "ability": "Rock Throw", "aid": 11115, "type": "cast", "dur": 0}]
    if titan:
        casts.append({"t": 20.0, "src": "Titan", "ability": "Landslide", "aid": 11121, "type": "cast", "dur": 0})
    return {"key": key, "kill": kill, "encounterID": 1074, "duration": 100.0, "lastPhase": 3, "fightPercentage": 50,
            "phases": [{"id": 3, "name": "Titan", "t": 0.0}], "casts": casts, "auras": [], "deaths": [],
            "hp": [{"name": "Titan", "max": 10, "add": False, "points": [[0.0, 100.0], [20.0, 30.0]]}],
            "url": "u", "label": key}


@pytest.fixture
def app(tmp_path):
    points = tmp_path / "UWU.json"
    shutil.copy(ROOT / "prog_points" / "UWU.json", points)
    cache = logs.Cache(tmp_path / "cache", "UWU")
    cache.put(pull("A#1", True))
    cache.put(pull("B#2", False, titan=False))
    gate = threading.Event()
    downloaded = []

    def download(client, code, fight, metas):
        gate.wait(5)
        downloaded.append((code, fight))
        return pull(logs.pull_key(code, fight), False)

    def find(client, raw, spec, skip):
        return [{"key": "C#3", "code": "C", "fight": 3, "skip": sorted(skip), "want": spec.want}]

    a = server.App("UWU", points, cache, client=None, budget=logs.Budget(limit=600),
                   downloader=download, finder=find)
    a.gate, a.downloaded = gate, downloaded
    srv = server.make_server(a, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    a.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield a
    gate.set()
    srv.shutdown()


def call(app, path, body=None):
    req = urllib.request.Request(app.base + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_state_lists_cached_pulls_and_budget(app):
    st, body = call(app, "/api/state")
    assert st == 200 and body["short"] == "UWU"
    assert [p["key"] for p in body["pulls"]] == ["A#1", "B#2"]
    assert body["budget"]["limit"] == 600 and body["doc"]["points"][0]["name"] == "Fresh"
    assert body["encounters"] == [1074, 1061, 1048, 1042]
    assert body["enemies"] == ["Titan"]


def test_evaluate_reports_errors_for_invalid_points(app):
    st, body = call(app, "/api/evaluate", {"doc": {"points": [{"name": "x", "conditions": []}]}})
    assert st == 200 and "no conditions" in body["error"]


def test_evaluate_returns_group_summary_and_hp(app):
    doc = {"points": [{"name": "Gaols", "conditions": [{"type": "cast", "aid": 11115}]},
                      {"name": "Woke", "conditions": [{"type": "cast", "aid": 11121}]}]}
    st, body = call(app, "/api/evaluate", {"doc": doc, "enemy": "Titan"})
    assert st == 200
    assert body["summary"][1]["hits"] == {"clears": [1, 1], "wipes": [0, 1]}
    assert body["scores"]["A#1"] == {"0": 10.0, "1": 20.0}
    assert body["hp"]["A#1"] == {"0": 100.0, "1": 30.0}
    st, split = call(app, "/api/evaluate", {"doc": doc, "by": 1})
    assert split["groups"] == {"reached #1": ["A#1"], "not #1": ["B#2"]}


def test_evaluate_shows_which_pulls_went_past_a_gate_without_solving_it(app):
    doc = {"points": [{"name": "Gaols", "conditions": [{"type": "cast", "aid": 11115}],
                       "gate": {"name": "Landslide first", "conditions": [{"type": "cast", "aid": 11121}]}}]}
    st, body = call(app, "/api/evaluate", {"doc": doc})
    assert body["scores"]["B#2"] == {"0": 10.0}                  # the gate does not change the score
    assert body["unsolved"] == {"A#1": [], "B#2": [0]}
    assert body["summary"][0]["gate"] == [1, 2]                  # solved in 1 of the 2 pulls that got there


def test_casts_table_can_merge_same_name_variants(app):
    st, rows = call(app, "/api/casts", {"kind": "casts", "merge": True})
    assert st == 200 and all(r["aid"] is None and r["aids"] for r in rows["rows"])


def test_casts_table_and_pull(app):
    st, rows = call(app, "/api/casts", {"kind": "casts"})
    assert st == 200 and rows["rows"][0]["name"] == "Landslide"
    st, auras = call(app, "/api/casts", {"kind": "auras"})
    assert auras["rows"] == []
    assert auras["no_party"] == 2                                # both cached without the party's debuffs
    st, p = call(app, "/api/pull?key=A%231")
    assert st == 200 and p["key"] == "A#1"
    assert call(app, "/api/pull?key=nope")[0] == 404


def test_find_skips_cached(app):
    st, body = call(app, "/api/find", {"spec": {"kind": "wipes", "want": 5, "bogus": 1}})
    assert st == 200 and body["found"][0]["skip"] == ["A#1", "B#2"] and body["found"][0]["want"] == 5


def test_download_job_fetches_only_uncached_and_reports_progress(app):
    st, body = call(app, "/api/download", {"keys": ["A#1", "C#3", "D#4"]})
    assert st == 200 and body["total"] == 2
    assert call(app, "/api/download", {"keys": ["E#5"]})[0] == 409
    app.gate.set()
    for _ in range(100):
        st, prog = call(app, "/api/progress")
        if not prog["running"]:
            break
        time.sleep(0.02)
    assert prog["done"] == 2 and prog["error"] is None
    assert app.downloaded == [("C", 3), ("D", 4)]
    assert [p["key"] for p in call(app, "/api/state")[1]["pulls"]] == ["A#1", "B#2", "C#3", "D#4"]
    call(app, "/api/drop", {"keys": ["D#4"]})
    assert len(call(app, "/api/state")[1]["pulls"]) == 3


def test_download_stops_with_the_budget_reason(app):
    app.budget.limit = 0
    app.downloader = lambda client, code, fight, metas: app.budget.check()
    call(app, "/api/download", {"keys": ["C#3"]})
    for _ in range(100):
        prog = call(app, "/api/progress")[1]
        if not prog["running"]:
            break
        time.sleep(0.02)
    assert "--budget" in prog["error"]


def test_download_skips_archived_reports_and_goes_on(app):
    def download(client, code, fight, metas):
        if code == "X":
            raise FFLogsError("This report is archived. Only subscribers can view archived reports.")
        return pull(logs.pull_key(code, fight), False)
    app.downloader = download
    call(app, "/api/download", {"keys": ["X#1", "C#3"]})
    for _ in range(100):
        prog = call(app, "/api/progress")[1]
        if not prog["running"]:
            break
        time.sleep(0.02)
    assert prog["error"] is None and prog["done"] == 2 and prog["skipped"] == ["X#1"]
    assert "C#3" in [p["key"] for p in call(app, "/api/state")[1]["pulls"]]


def test_refresh_downloads_cached_pulls_again(app):
    app.gate.set()
    st, body = call(app, "/api/download", {"keys": ["A#1", "C#3"], "refresh": True})
    assert st == 200 and body["total"] == 2
    for _ in range(100):
        if not call(app, "/api/progress")[1]["running"]:
            break
        time.sleep(0.02)
    assert app.downloaded == [("A", 1), ("C", 3)]


def test_pulls_without_phase_data_are_listed_but_left_out_of_the_counts(app):
    broken = pull("Z#9", False)
    broken["phases"] = [{"id": 1, "t": 0.0}]
    broken["hp"] = [{"name": "Twintania", "max": 1, "add": False, "points": [[0.0, 100.0], [150.0, 0.0]]},
                    {"name": "Nael Deus Darnus", "max": 1, "add": False, "points": [[170.0, 100.0], [240.0, 60.0]]}]
    app.cache.put(broken)
    app.pulls[broken["key"]] = broken
    st = call(app, "/api/state")[1]
    assert {p["key"]: p["ignored"] for p in st["pulls"]} == {"A#1": False, "B#2": False, "Z#9": True}
    ev = call(app, "/api/evaluate", {"doc": st["doc"]})[1]
    assert "Z#9" not in ev["scores"] and "Z#9" not in ev["order"]
    assert all("Z#9" not in keys for keys in ev["groups"].values())


def test_save_writes_file_and_rejects_invalid(app):
    st, state = call(app, "/api/state")
    doc = state["doc"]
    doc["points"] = doc["points"][:2]
    st, body = call(app, "/api/save", {"doc": doc})
    assert st == 200 and body["ok"]
    assert len(json.loads(app.points_path.read_text())["points"]) == 2
    doc["points"][0]["conditions"] = []
    assert call(app, "/api/save", {"doc": doc})[0] == 400


def test_unknown_path_is_404(app):
    assert call(app, "/api/nothing")[0] == 404


def test_page_only_calls_endpoints_the_server_has():
    page = (ROOT / "tools" / "progpoint_editor" / "page.html").read_text(encoding="utf-8")
    used = set(re.findall(r"""\bapi\(["']([a-z]+)""", page))
    assert used and used <= set(server.ROUTES)


def test_requests_from_other_sites_are_refused(app):
    port = app.base.rsplit(":", 1)[1]
    req = urllib.request.Request(app.base + "/api/save", data=b'{"doc": {}}', headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 415
    req = urllib.request.Request(app.base + "/api/state", headers={"Host": "evil.example:" + port})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403
    req = urllib.request.Request(app.base + "/api/state", headers={"Host": "localhost:" + port})
    assert urllib.request.urlopen(req, timeout=5).status == 200


def test_locate_says_when_one_condition_fires_in_each_pull(app):
    st, body = call(app, "/api/locate", {"cond": {"type": "cast", "aid": 11121, "source": "Titan"}})
    assert st == 200 and body == {"times": {"A#1": 20.0}}
    assert call(app, "/api/locate", {"cond": {"type": "nope"}})[0] == 400
