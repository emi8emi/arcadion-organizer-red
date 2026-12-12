"""The FFLogs prog map: fight targets from the prog point files, and the checkpoint a pull reached."""
import shutil

import pytest

from bot import cleanup_passes, prog_map, progpoints, progscore
from test_progscore import REAL_POINTS_DIR


def use_files(ctx, tmp_path, *names):
    """Sync only these real prog point files, and point the config at them."""
    for n in names:
        shutil.copy(REAL_POINTS_DIR / f"{n}.json", tmp_path / f"{n}.json")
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
    doc = json.loads((REAL_POINTS_DIR / "M9S.json").read_text())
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


# ---------------------------------------------------------------- the scan (scripted FFLogs)

import re

from bot import prog_scorer
from conftest import NOW, run_async


class ScriptedLogs:
    """Answers the scan's queries from canned data and records them. Every request costs 1 point."""

    def __init__(self, kills=None, reports=(), fights=None, actors=None, character=True, hidden=False, more=False,
                 archived=()):
        self.archived = set(archived)
        self.kills, self.reports = kills or {}, list(reports)
        self.fights, self.actors = fights or {}, actors or {}
        self.character, self.hidden, self.more = character, hidden, more
        self.queries = []

    async def rate_limit(self):
        return 3600, 0, 3600

    async def query(self, q, v):
        self.queries.append((q, v))
        if any(f'"{code}"' in q for code in self.archived):               # FFLogs rejects the whole request
            from bot.fflogs_api import FFLogsError
            raise FFLogsError("FFLogs rejected the request: This report has been archived.")
        if "encounterRankings" in q:
            data = {"characterData": {"character": None if not self.character else {
                "id": 900, "hidden": self.hidden,
                **{f"e{e}": self.kills.get(int(e), {"totalKills": 0, "ranks": []})
                   for e in re.findall(r"e(\d+): encounterRankings", q)}}}}
        elif "recentReports" in q:
            page = v["page"]
            chunk = self.reports[(page - 1) * 100: page * 100]
            data = {"characterData": {"character": {"recentReports": {
                "has_more_pages": self.more or len(self.reports) > page * 100,
                "data": [{"code": c, "startTime": t, "zone": None if z is None else {"id": z}} for c, t, z in chunk]}}}}
        elif "masterData" in q:
            code = re.search(r'report\(code: "(\w+)"\)', q).group(1)
            data = {"reportData": {"report": {"masterData": {"actors": self.actors.get(code, [])}}}}
        else:
            data = {"reportData": {f"r{j}": (None if self.fights.get(code, []) is None
                                             else {"fights": self.fights.get(code, [])})
                                   for j, code in re.findall(r'r(\d+): report\(code: "(\w+)"\)', q)}}
        if "rateLimitData" in q:
            data["rateLimitData"] = {"currentRequest": {"application": 1.0, "total": 1.0}}
        return data

    def asked(self, needle):
        return [q for q, _ in self.queries if needle in q]


ANN = [{"id": 1, "name": "Ann Tank", "server": "Exodus"}, {"id": 5, "name": "Bob Healer", "server": "Exodus"}]


def ann(ctx):
    ctx.db.upsert_player(7, "Ann", now=NOW)
    return ctx.db.conn.execute(
        "INSERT INTO characters (discord_id, lodestone_id, name, world, fflogs_id, verified_utc) "
        "VALUES ('7', 'LANN', 'Ann Tank', 'Exodus', 900, 'x') RETURNING *").fetchone()


@pytest.fixture(autouse=True)
def full(monkeypatch):
    """The vendored scorer, scripted: SCORED[(code, fight id)] = checkpoint idx it finds. Records (encounter, doc
    point idxs) per call and spends one query per scored pull, so the meter sees it. By default it finds nothing."""
    scored, calls = {}, []

    def player_pulls(client, code, name, enc, server=None):
        calls.append(enc)
        client.query("query { reportData { report { events { data } } } }", {})
        return {"startTime": 0}, [{"id": f, "startTime": 0, "kill": False, "name": "x"} for c, f in scored if c == code]

    def score_pull(client, code, meta, f, d):
        calls.append(sorted(p["idx"] for p in d["points"]))
        idx = scored[(code, f["id"])]
        pt = next(p for p in d["points"] if p["idx"] == idx)
        return {"highest": {"idx": idx, "phase": pt["phase"], "name": pt["name"], "t": 1.0},
                "reached": [{"idx": p["idx"]} for p in d["points"] if p["idx"] <= idx]}
    monkeypatch.setattr(prog_scorer, "player_pulls", player_pulls)
    monkeypatch.setattr(prog_scorer, "score_pull", score_pull)
    return scored, calls


def fpull(i, enc, abs_idx, pct, players=(1,), kill=False, diff=100):
    return {"id": i, "encounterID": enc, "difficulty": diff, "kill": kill, "startTime": 0, "endTime": 600000,
            "lastPhase": abs_idx + 1, "lastPhaseAsAbsoluteIndex": abs_idx, "lastPhaseIsIntermission": False,
            "fightPercentage": pct, "friendlyPlayers": list(players)}


def scan(ctx, logs, **kw):
    ctx.fflogs = logs
    return run_async(prog_map.scan_character(ctx, ann(ctx) if "char" not in kw else kw.pop("char"), **kw))


def test_cleared_everywhere_reads_no_reports(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA", "M9S")
    logs = ScriptedLogs(kills={1062: {"totalKills": 3, "ranks": []}, 101: {"totalKills": 2, "ranks": []}})
    res = scan(ctx, logs)
    assert len(logs.asked("recentReports")) == 1 and not logs.asked("fights(") and res.reports_read == 0
    tea = ctx.db.progress_of("LANN")[t["TEA"].fight_id]
    assert (tea["cleared"], tea["kills"], tea["checkpoint_idx"]) == (1, 3, prog_map.clear_idx(t["TEA"]))
    assert ctx.db.progress_of("LANN")[t["M9S"].fight_id]["cleared"] == 1
    assert progscore.get_scores(ctx.db, 1, 1075)["confirmed_idx"] == prog_map.clear_idx(t["TEA"])
    assert ctx.db.character_scan("LANN")["fflogs_id"] == 900


def test_uncleared_fight_uses_the_best_pull_the_character_was_in(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[("R1", 3000, 59), ("R2", 2000, 59), ("R3", 1000, 62)],
                        fights={"R1": [fpull(1, 1075, 4, 30.0, players=(5,))], "R2": [fpull(2, 1075, 2, 50.0)]},
                        actors={"R1": ANN, "R2": ANN})
    res = scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["TEA"].fight_id]
    assert (row["best_report"], row["best_fight_id"], row["checkpoint_idx"], row["cleared"]) == ("R2", 2, 2, 0)
    assert not any('"R3"' in q for q in logs.asked("fights("))                  # zone 62 is not TEA's
    assert res.reports_listed == 3 and res.reports_read == 2 and res.points == len(logs.queries)
    assert ctx.db.character_scan("LANN")["newest_report_start"] == 3000


def test_same_name_other_world_does_not_count(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    other = [{"id": 1, "name": "Ann Tank", "server": "Cactuar"}]
    logs = ScriptedLogs(reports=[("R1", 3000, 59), ("R2", 2000, 59)],
                        fights={"R1": [fpull(1, 1075, 4, 30.0)], "R2": [fpull(2, 1075, 2, 50.0)]},
                        actors={"R1": other, "R2": ANN})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["best_report"] == "R2"


@pytest.mark.parametrize("kw", [{"character": None}, {"hidden": True}])
def test_unknown_or_hidden_character_stores_nothing(ctx, tmp_path, kw):
    use_files(ctx, tmp_path, "TEA")
    res = scan(ctx, ScriptedLogs(**kw))
    assert res.per_fight == {} and ctx.db.progress_of("LANN") == {}


def test_null_report_skipped_zone_null_read(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[("R1", 3000, None), ("R2", 2000, 59)],
                        fights={"R1": [fpull(1, 1075, 3, 20.0)], "R2": None}, actors={"R1": ANN})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["best_report"] == "R1"


def test_incremental_scan_rereads_the_last_day_and_stops_before_it(ctx, tmp_path):
    """The newest report seen may have been a live log still uploading: it and the day before it are read again
    (pulls added to it since), older ones are not."""
    t = use_files(ctx, tmp_path, "TEA")
    day = 86_400_000
    ctx.db.save_scan("LANN", 900, 3.0 * day, NOW)
    logs = ScriptedLogs(reports=[("R1", 5 * day, 59), ("R2", 3 * day, 59), ("R3", 1 * day, 59)],
                        fights={"R1": [fpull(1, 1075, 1, 50.0)], "R2": [fpull(7, 1075, 3, 20.0)]},
                        actors={"R1": ANN, "R2": ANN})
    res = scan(ctx, logs, incremental=True)
    read = " ".join(logs.asked("fights("))
    assert '"R1"' in read and '"R2"' in read and '"R3"' not in read and res.reports_listed == 2
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["best_report"] == "R2"       # the pull added since
    assert ctx.db.character_scan("LANN")["newest_report_start"] == 5 * day


def test_only_five_pages_are_listed(ctx, tmp_path):
    use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[(f"C{i}", 10000 - i, 62) for i in range(700)])
    scan(ctx, logs)
    assert [v["page"] for q, v in logs.queries if "recentReports" in q] == [1, 2, 3, 4, 5]


def test_unranked_kill_in_reports_counts_as_cleared(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "DSR")
    logs = ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(4, 1076, 7, 0.0, kill=True)]},
                        actors={"R1": ANN})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["DSR"].fight_id]
    assert (row["cleared"], row["checkpoint_idx"]) == (1, prog_map.clear_idx(t["DSR"]))


def test_m12s_door_kills_alone_do_not_clear(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "M12S")
    logs = ScriptedLogs(kills={104: {"totalKills": 5, "ranks": []}})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["M12S"].fight_id]
    assert (row["cleared"], row["kills"], row["checkpoint_idx"]) == (0, 0, 3)


def test_uwu_best_pull_is_scored_from_casts(ctx, tmp_path, monkeypatch):
    t = use_files(ctx, tmp_path, "UWU")
    doc = t["UWU"].doc
    monkeypatch.setattr(prog_scorer, "player_pulls",
                        lambda client, code, name, enc, server=None: ({"startTime": 0}, [{"id": 3, "startTime": 0,
                                                                                         "kill": False, "name": "x"}]))

    def score_pull(client, code, meta, f, d):
        pt = next(p for p in d["points"] if p["idx"] == 18)
        return {"highest": {"idx": 18, "phase": pt["phase"], "name": pt["name"], "t": 1.0},
                "reached": [{"idx": i} for i in range(19)]}
    monkeypatch.setattr(prog_scorer, "score_pull", score_pull)
    logs = ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(3, 1074, 4, 10.0)]}, actors={"R1": ANN})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["UWU"].fight_id]["checkpoint_idx"] == 18
    assert progscore.get_scores(ctx.db, 1, doc["encounter_id"])["confirmed_idx"] == 18


# ---------------------------------------------------------------- showing it

ALL = ("UCoB", "UWU", "TEA", "DSR", "TOP", "FRU", "DMU", "M9S", "M10S", "M11S", "M12S")


def test_feedback_prog_shows_the_map(ctx, tmp_path):
    from bot import characters as ch
    from bot.prog_check import map_lines, report_lines
    t = use_files(ctx, tmp_path, *ALL)
    ctx.db.upsert_player(7, "Ann", now=NOW)
    for lid in ("LA", "LB"):
        ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) "
                            "VALUES ('7', ?, ?, 'Exodus', 'x')", (lid, f"Ann {lid}"))
    ctx.db.conn.commit()
    ctx.db.upsert_progress("LA", t["TEA"].fight_id, {"kills": 3, "cleared": 1,
                                                    "checkpoint_idx": prog_map.clear_idx(t["TEA"])}, NOW)
    ctx.db.upsert_progress("LB", t["DSR"].fight_id, {
        "best_report": "AbCd", "best_fight_id": 12, "best_encounter": 1076, "best_phase": 3, "best_phase_abs": 2,
        "best_boss_pct": 41.5, "best_at_utc": "2026-11-20T21:00:00+00:00", "checkpoint_idx": 2}, NOW)
    text = "\n".join(map_lines(ctx, 7))
    assert text.startswith("FFLogs map:")
    assert "TEA: cleared (×3)" in text
    assert "DSR: P3: Nidhogg · Fresh (41.5%, 2026-11-20) https://www.fflogs.com/reports/AbCd#fight=12" in text
    assert "UCoB: no logs" in text and len(text) < 1500
    assert "FFLogs map:" in "\n".join(report_lines(ctx, 7, ctx.db.fight(t["TEA"].fight_id), 100))
    a = ctx.db.conn.execute("SELECT id FROM characters WHERE lodestone_id = 'LA'").fetchone()["id"]
    ch.delete_character(ctx.db, 7, a, now=NOW)
    assert "TEA: no logs" in "\n".join(map_lines(ctx, 7))


def test_a_long_prog_report_is_split_not_cut(ctx, tmp_path, monkeypatch):
    from bot import handlers, prog_check
    from conftest import organizer
    use_files(ctx, tmp_path, "TEA")
    lines = [f"line {i:03d} " + "x" * 60 for i in range(60)]                # ~4,000 characters
    monkeypatch.setattr(prog_check, "report_lines", lambda ctx, pid, fight, guild_id: lines)
    it = organizer()
    run_async(handlers.prog_check(ctx, it, type("M", (), {"id": 2})(), "TEA"))
    assert all(len(t) <= 2000 for t in it.texts) and len(it.texts) >= 3
    assert "line 059" in it.text


# ---------------------------------------------------------------- review fixes


def test_m12s_lindwurm_ii_wipe_beats_a_door_kill(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "M12S")
    logs = ScriptedLogs(reports=[("R1", 3000, 73)], actors={"R1": ANN},
                        fights={"R1": [fpull(1, 104, 0, 0.0, kill=True, diff=101), fpull(2, 105, 0, 30.0, diff=101)]})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["M12S"].fight_id]
    assert (row["best_encounter"], row["checkpoint_idx"], row["cleared"]) == (105, 6, 0)
    logs = ScriptedLogs(reports=[("R0", 4000, 73)], actors={"R0": ANN},       # a later door kill does not replace it
                        fights={"R0": [fpull(3, 104, 0, 0.0, kill=True, diff=101)]})
    ctx.fflogs = logs
    run_async(prog_map.scan_character(ctx, ctx.db.conn.execute("SELECT * FROM characters").fetchone()))
    assert ctx.db.progress_of("LANN")[t["M12S"].fight_id]["best_encounter"] == 105


def test_an_archived_report_is_skipped_not_the_whole_batch(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[("R1", 3000, 59), ("R2", 2000, 59), ("R3", 1000, 59)], archived={"R2"},
                        fights={"R1": [fpull(1, 1075, 1, 50.0)], "R3": [fpull(3, 1075, 4, 20.0)]},
                        actors={"R1": ANN, "R3": ANN})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["best_report"] == "R3"


def test_an_archived_report_in_the_players_check_is_skipped(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")

    class Partly(ScriptedLogs):                                     # the pulls read fine, the player list does not
        async def query(self, q, v):
            if "masterData" in q and '"R1"' in q:
                from bot.fflogs_api import FFLogsError
                raise FFLogsError("FFLogs rejected the request: This report has been archived.")
            return await super().query(q, v)
    logs = Partly(reports=[("R1", 3000, 59), ("R2", 2000, 59)], actors={"R2": ANN},
                  fights={"R1": [fpull(1, 1075, 4, 20.0)], "R2": [fpull(2, 1075, 1, 50.0)]})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["best_report"] == "R2"


def test_an_unknown_character_waits_a_week_before_the_next_scan(ctx, tmp_path):
    from datetime import timedelta
    use_files(ctx, tmp_path, "TEA")
    scan(ctx, ScriptedLogs(character=None))
    assert ctx.db.character_scan("LANN") is not None
    assert ctx.db.characters_due_refresh(NOW - timedelta(days=7)) == []


def test_a_shared_report_full_of_other_groups_still_finds_the_characters_pull(ctx, tmp_path):
    """A big report logged for many parties: the furthest pulls are other groups'. Seen live (Senbon Zakura, DM)."""
    t = use_files(ctx, tmp_path, "TEA")
    others = [fpull(i, 1075, 4, 10.0 + i, players=(5,)) for i in range(1, 30)]          # 29 better pulls, not Ann's
    logs = ScriptedLogs(reports=[("BIG", 3000, 59)], actors={"BIG": ANN},
                        fights={"BIG": others + [fpull(99, 1075, 2, 40.0)]})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["TEA"].fight_id]
    assert (row["best_fight_id"], row["best_phase_abs"]) == (99, 2)
    assert sum("masterData" in q for q, _ in logs.queries) == 1                         # one player list per report


# ---------------------------------------------------------------- full scoring of the best pull

def test_the_best_pull_of_an_older_version_is_fully_scored(ctx, tmp_path, full):
    scored, calls = full
    t = use_files(ctx, tmp_path, "UWU")
    scored[("R1", 3)] = 12
    logs = ScriptedLogs(reports=[("R1", 3000, 43)], fights={"R1": [fpull(3, 1061, 4, 10.0)]}, actors={"R1": ANN})
    res = scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["UWU"].fight_id]["checkpoint_idx"] == 12
    assert calls[0] == 1061                                              # scored as the version it was pulled in
    assert any("events" in q for q, _ in logs.queries) and res.points == len(logs.queries)      # the full scoring is metered too


def test_a_phase_based_fight_is_fully_scored_and_never_lowered(ctx, tmp_path, full):
    scored, calls = full
    t = use_files(ctx, tmp_path, "TEA")
    scored[("R1", 3)] = 0                                                # the scorer sees less than the summary
    logs = ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(3, 1075, 2, 40.0)]}, actors={"R1": ANN})
    scan(ctx, logs)
    assert calls and calls[0] == 1075                                    # scored even without cast conditions
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["checkpoint_idx"] == 2       # the summary's P2 stands


def test_a_lindwurm_ii_pull_is_scored_against_its_own_part(ctx, tmp_path, full):
    scored, calls = full
    t = use_files(ctx, tmp_path, "M12S")
    scored[("R1", 2)] = 6
    logs = ScriptedLogs(reports=[("R1", 3000, 73)], actors={"R1": ANN},
                        fights={"R1": [fpull(2, 105, 0, 60.0, diff=101)]})
    scan(ctx, logs)
    assert calls == [105, [4, 5, 6, 7, 8]]                               # Lindwurm II's points (and Clear) only
    assert ctx.db.progress_of("LANN")[t["M12S"].fight_id]["checkpoint_idx"] == 6


def test_kill_dates_come_from_the_rankings(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(kills={1062: {"totalKills": 2, "ranks": [{"startTime": 1_700_000_000_000},
                                                                  {"startTime": 1_760_000_000_000}]}})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["last_kill_utc"].startswith("2025-10-09")


def test_cleared_everywhere_still_learns_the_newest_report(ctx, tmp_path):
    use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(kills={1062: {"totalKills": 1, "ranks": []}}, reports=[("R9", 5000, 77)], more=True)
    scan(ctx, logs)
    assert ctx.db.character_scan("LANN")["newest_report_start"] == 5000
    assert len(logs.asked("recentReports")) == 1 and not logs.asked("fights(")


def test_last_played_is_the_newest_report_with_a_pull_of_the_fight(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[("R0", 4000, 77), ("R1", 3000, 59), ("R2", 2000, 59)],
                        fights={"R1": [fpull(1, 1075, 1, 80.0)], "R2": [fpull(2, 1075, 2, 50.0)]},
                        actors={"R1": ANN, "R2": ANN})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["TEA"].fight_id]
    assert row["best_report"] == "R2" and row["last_played_utc"] == prog_map.iso_ms(3000)


def test_a_full_read_with_changed_prog_points_lets_an_inflated_reach_drop(ctx, tmp_path):
    """Reach stored with older prog points (here #5) is replaced by what the current points say (#2), in the map and
    in prog_scores; an incremental read can't lower it (it saw only new reports) and leaves it due a full read."""
    from bot import progpoints
    t = use_files(ctx, tmp_path, "TEA")
    char = ann(ctx)
    doc, fid = t["TEA"].doc, t["TEA"].fight_id
    ctx.db.upsert_progress("LANN", fid, {"checkpoint_idx": 5}, NOW, points_hash="older", full=True)
    old = {**prog_scorer.new_state(doc, "Ann Tank", doc["encounter_id"]), "points_hash": "older"}
    progscore.save_state(ctx.db, char["id"], doc["encounter_id"], old, NOW)
    progscore.record_result(ctx.db, char["id"], doc["encounter_id"], {"idx": 5, "pull": None}, "normal", old, NOW)
    logs = lambda: ScriptedLogs(reports=[("R2", 2000, 59)], fights={"R2": [fpull(2, 1075, 2, 50.0)]},  # noqa: E731
                                actors={"R2": ANN})
    scan(ctx, logs(), char=char, incremental=True)
    assert ctx.db.progress_of("LANN")[fid]["checkpoint_idx"] == 5
    ctx.db.conn.execute("DELETE FROM character_scans")
    scan(ctx, logs(), char=char)
    row = ctx.db.progress_of("LANN")[fid]
    assert (row["checkpoint_idx"], row["points_hash"]) == (2, progpoints.fingerprint(doc))
    assert progscore.get_scores(ctx.db, char["id"], doc["encounter_id"])["confirmed_idx"] == 2


def test_a_renamed_character_keeps_the_reach_of_its_old_reports_after_a_prog_point_change(ctx, tmp_path):
    """Their best report lists them under their old name: not finding them in it is no reason to lower their reach."""
    t = use_files(ctx, tmp_path, "TEA")
    char = ann(ctx)
    fid = t["TEA"].fight_id
    ctx.db.upsert_progress("LANN", fid, {"checkpoint_idx": 5, "best_report": "R1", "best_fight_id": 1,
                                         "best_phase_abs": 4, "best_boss_pct": 10.0}, NOW, points_hash="older", full=True)
    old_name = [{"id": 1, "name": "Ann Oldname", "server": "Exodus"}]
    logs = ScriptedLogs(reports=[("R2", 3000, 59), ("R1", 2000, 59)],
                        fights={"R1": [fpull(1, 1075, 4, 10.0)], "R2": [fpull(2, 1075, 2, 50.0)]},
                        actors={"R1": old_name, "R2": ANN})
    scan(ctx, logs, char=char)
    assert ctx.db.progress_of("LANN")[fid]["checkpoint_idx"] == 5


# ---------------------------------------------------------------- cleanup passes

def shipped_uwu(ctx, tmp_path):
    """The shipped UWU (phase conditions, Nails = 2 and Gaols = 5 tagged cleanup) as the only fight."""
    from pathlib import Path
    shutil.copy(Path(__file__).resolve().parent.parent / "prog_points" / "UWU.json", tmp_path / "UWU.json")
    progscore.sync_fights(ctx.db, tmp_path)
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    return {t.short: t for t in prog_map.load_targets(ctx)}["UWU"]


def titan_logs(full):
    """Three Titan pulls (phase abs 2) that each got to Mario kart (6), one past Gaols (5)."""
    scored, _ = full
    scored.update({("R1", i): 6 for i in (1, 2, 3)})
    return ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(i, 1074, 2, 10.0 * i, diff=0)
                                                                   for i in (1, 2, 3)]}, actors={"R1": ANN})


def test_the_scan_stores_cleanup_passes(ctx, tmp_path, full):
    uwu = shipped_uwu(ctx, tmp_path)
    scan(ctx, titan_logs(full))
    assert ctx.db.progress_of("LANN")[uwu.fight_id]["checkpoint_idx"] == 6
    assert ctx.db.cleanup_passes(["LANN"], uwu.fight_id, cleanup_passes.counted_with(uwu.doc)) == {"LANN": {5: 3}}


def test_a_rescan_does_not_double_count(ctx, tmp_path, full):
    uwu = shipped_uwu(ctx, tmp_path)
    ctx.cfg["cleanup_passes_needed"] = 5
    scan(ctx, titan_logs(full))
    ctx.fflogs = titan_logs(full)
    run_async(prog_map.scan_character(ctx, ctx.db.conn.execute("SELECT * FROM characters WHERE lodestone_id = 'LANN'")
                                      .fetchone()))
    assert ctx.db.cleanup_passes(["LANN"], uwu.fight_id, cleanup_passes.counted_with(uwu.doc)) == {"LANN": {5: 3}}


def test_no_cleanup_to_count_costs_nothing_extra(ctx, tmp_path, monkeypatch):
    from bot import cleanup_passes
    uwu = shipped_uwu(ctx, tmp_path)

    async def boom(*a, **kw):
        raise AssertionError("nothing to count, nothing to spend")
    monkeypatch.setattr(cleanup_passes, "count", boom)
    logs = ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(1, 1074, 4, 50.0, diff=0)]}, actors={"R1": ANN})
    scan(ctx, logs)                                       # Ultima Weapon: both cleanups 3+ below the logs
    assert ctx.db.cleanup_passes(["LANN"], uwu.fight_id, cleanup_passes.counted_with(uwu.doc)) == {"LANN": {}}


def test_a_full_read_that_finds_no_pull_leaves_the_passes_uncounted(ctx, tmp_path, full):
    uwu = shipped_uwu(ctx, tmp_path)
    ctx.db.upsert_progress("LANN", uwu.fight_id, {"checkpoint_idx": 6}, NOW)
    ctx.db.save_cleanup_passes("LANN", uwu.fight_id, {5: [("OLD", 1)]}, "old points", full=True)
    logs = ScriptedLogs(reports=[("R1", 3000, 59)], fights={"R1": [fpull(1, 1074, 2, 10.0, players=(5,), diff=0)]},
                        actors={"R1": ANN})                # only another group's pull: no best pull found
    scan(ctx, logs)
    assert ctx.db.cleanup_passes(["LANN"], uwu.fight_id, cleanup_passes.counted_with(uwu.doc)) == {}   # not "0 passes"
    assert ctx.db.pass_pulls("LANN", uwu.fight_id) == ("old points", {5: {("OLD", 1)}})                # nor wiped


def test_counting_after_a_prog_point_change_uses_the_new_logs(ctx, tmp_path, full):
    uwu = shipped_uwu(ctx, tmp_path)
    ctx.db.upsert_progress("LANN", uwu.fight_id, {"checkpoint_idx": 9}, NOW, points_hash="old points")
    scan(ctx, titan_logs(full))                           # rescored with the new points: Mario kart (6)
    assert ctx.db.cleanup_passes(["LANN"], uwu.fight_id, cleanup_passes.counted_with(uwu.doc)) == {"LANN": {5: 3}}


def test_the_summary_never_credits_time_spent_inside_a_later_phase():
    """The report list only says which phase a pull got to, not when: 'N s into phase 2' needs the full scorer."""
    from types import SimpleNamespace
    doc = {"encounter_id": 1, "points": [
        {"idx": 0, "phase": "P1", "name": "Fresh", "mode": "all", "conditions": [{"type": "time", "gte": 0}]},
        {"idx": 1, "phase": "P2", "name": "P2 start", "mode": "all", "conditions": [{"type": "phase", "id": 2}]},
        {"idx": 2, "phase": "P2", "name": "P2 +60s", "mode": "all",
         "conditions": [{"type": "time", "gte": 60, "since_phase": 2}]}]}
    target = SimpleNamespace(doc=doc, parts=None)
    pull = {"encounterID": 1, "startTime": 0, "endTime": 100_000, "kill": False, "lastPhaseAsAbsoluteIndex": 1,
            "fightPercentage": 50.0}
    assert prog_map.summary_checkpoint(target, pull) == 1
