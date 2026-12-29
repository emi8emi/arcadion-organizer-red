"""Automatic FFLogs lookups: new characters, and the members of a party that ended."""
import logging
from datetime import timedelta

import pytest

from bot import prog_queue, prog_scorer, progscore
from bot.dashboard import collect, detail_text
from bot.db import iso, parse_iso
from bot.fflogs_api import FFLogsError
from bot.votes import party_validation, submit_furthest
from conftest import NOW, run_async
from test_progscore import REAL_POINTS_DIR, add_char, make_state, synced
from test_votes import ENDED, at, two_parties

UP_TO = lambda n: list(range(n + 1))                                  # noqa: E731


class Logs:
    """FFLogs stand-in: lists each character's reports (one report, one pull per entry of `pulls`), optionally failing.
    `asked` records whose reports were listed; names in `unknown` are characters FFLogs doesn't know."""
    def __init__(self, now, ctx=None):
        self.fail, self.calls, self.now, self.ctx = False, 0, now, ctx
        self.asked, self.unknown = [], set()

    async def query(self, q, v):
        self.calls += 1
        if self.fail:
            raise self.fail if isinstance(self.fail, Exception) else FFLogsError("down")
        name = v.get("name") or self.ctx.db.conn.execute("SELECT name FROM characters WHERE fflogs_id = ?",
                                                         (v["id"],)).fetchone()["name"]
        self.asked.append(name)
        if name in self.unknown:
            return {"characterData": {"character": None}}
        fights = [{"id": i, "encounterID": 1074, "kill": False, "lastPhase": 1, "fightPercentage": 90.0 - i}
                  for i, _ in enumerate(self.table.get(name, []))]
        return {"characterData": {"character": {"recentReports": {"data": [
            {"code": "R", "startTime": ms(self.now - timedelta(hours=1)), "endTime": ms(self.now),
             "fights": fights}]}}}}

    async def identity(self, **kw):
        return None


class Table(dict):
    players = None

    def __init__(self):
        super().__init__()
        self.reads = []                                # report codes whose players were read
        self.running = []                              # starts (epoch ms) of pulls FFLogs still marks as going


@pytest.fixture
def pulls(monkeypatch):
    """PULLS[name] = [(epoch ms, reached idx list)]: what the scorer 'finds' for each character. `pulls.players`
    (names) are the players in every report; by default every character of the table, world Exodus."""
    table = Logs.table = Table()

    async def players(ctx, code, encounters, start, end):
        table.reads.append(code)
        names = table.players if table.players is not None else list(table)
        return ({(n.lower(), "" if n == "Limit Break" else "exodus"): n for n in names},     # as FFLogs has it
                list(table.running))
    monkeypatch.setattr(prog_queue, "report_players", players)

    async def fake(async_query, doc, state, name, encounter, **kw):
        fresh = make_state(doc, [r for _, r in table.get(name, [])] or [[0]])
        code = (kw.get("reports") or ["R"])[0]                         # pulls are keyed by their report, as for real
        state["pulls"] = {k.replace("R#", f"{code}#"): {**p, "at": table[name][i][0] if name in table else p["at"]}
                          for i, (k, p) in enumerate(fresh["pulls"].items())} if name in table else {}
        prog_scorer.refresh_highest(state)
        return state
    monkeypatch.setattr(prog_scorer, "score_player_async", fake)

    def player_pulls(client, code, name, encounter, server=None):          # the registration reads single pulls
        return {"startTime": 0}, [{"id": i, "startTime": at, "kill": False, "name": "The Ultima Weapon",
                                   "reached": reached} for i, (at, reached) in enumerate(table.get(name, []))]

    def score_pull(client, code, meta, fight, doc):
        top = max(fight["reached"])
        pt = next(p for p in doc["points"] if p["idx"] == top)
        return {"highest": {"idx": top, "phase": pt["phase"], "name": pt["name"], "t": 1.0},
                "reached": [{"idx": i} for i in fight["reached"]]}
    monkeypatch.setattr(prog_scorer, "player_pulls", player_pulls)
    monkeypatch.setattr(prog_scorer, "score_pull", score_pull)
    return table


def ms(dt):
    return dt.timestamp() * 1000


def setup_party(ctx, make_run, clock):
    synced(ctx)
    run, pa, pb = two_parties(ctx, make_run)
    at(clock, ENDED)
    ctx.fflogs = Logs(clock["now"], ctx)
    for i in range(1, 9):
        add_char(ctx, uid=i, name=f"Char {i}", fflogs_id=1000 + i)
    return run, pa, pb


def end(ctx, pid):
    party = ctx.db.party(pid)
    assert ctx.db.end_party(pid, ctx.now(), "auto", 120)
    return party


@pytest.fixture
def scans(monkeypatch):
    """Replaces the prog map scan: records (character name, persist, incremental); fails while ctx.fflogs.fail."""
    from bot import prog_map
    calls = []

    async def fake(ctx, char, *, persist=True, incremental=False):
        if getattr(ctx.fflogs, "fail", False):
            raise FFLogsError("down")
        calls.append((char["name"], persist, incremental))
        for t in prog_map.load_targets(ctx):
            ctx.db.upsert_progress(char["lodestone_id"], t.fight_id, {"kills": 0}, ctx.now())
        ctx.db.save_scan(char["lodestone_id"], char["fflogs_id"], None, ctx.now())
        return prog_map.ScanResult(points=3.0, by_kind={"kills": 3.0})
    monkeypatch.setattr(prog_map, "scan_character", fake)
    return calls


class Budget(Logs):
    """Logs with an hourly budget already `spent` points into."""
    def __init__(self, now, ctx, spent):
        super().__init__(now, ctx)
        self.spent = spent

    async def rate_limit(self):
        return 3600, self.spent, 600


def char_named(ctx, name):
    return ctx.db.conn.execute("SELECT * FROM characters WHERE name = ?", (name,)).fetchone()


def test_registration_runs_the_scan(ctx, scans, clock):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ctx.db.upsert_player(7, "Ann", prog_index=15, fight_id=1, now=NOW)
    char = char_named(ctx, "Ann Tank")
    assert prog_queue.enqueue_registration(ctx, char) is not None
    assert prog_queue.enqueue_registration(ctx, char) is None            # already waiting
    assert run_async(prog_queue.run_jobs(ctx)) == 1
    assert scans == [("Ann Tank", True, False)]
    assert ctx.db.get_player(7, 1)["prog_index"] == 15
    assert ctx.db.prog_job_counts() == {"done": 1}


def test_registrations_are_spread_out_and_a_failing_fflogs_delays_the_job(ctx, scans, clock):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    for i, name in enumerate(("Ann Tank", "Bo Heal", "Cy Dps"), 1):
        add_char(ctx, uid=i, name=name, fflogs_id=900 + i)
    prog_queue.backfill(ctx)
    assert run_async(prog_queue.run_jobs(ctx)) == 1                      # prog_register_per_minute = 1
    assert ctx.db.prog_job_counts() == {"done": 1, "queued": 2}
    ctx.fflogs.fail = True
    assert run_async(prog_queue.run_jobs(ctx)) == 0                      # FFLogs fails: stop, keep the job
    [job, _] = ctx.db.conn.execute("SELECT * FROM prog_jobs WHERE status = 'queued' ORDER BY id").fetchall()
    assert job["errors"] == 1 and "down" in job["last_error"] and parse_iso(job["due_utc"]) > NOW
    ctx.fflogs.fail = False
    clock["now"] = NOW + timedelta(minutes=11)
    ctx.now = lambda: clock["now"]
    assert run_async(prog_queue.run_jobs(ctx)) == 1


def test_budget_guard_holds_registrations_at_51_percent(ctx, scans, pulls, make_run, clock):
    run, pa, pb = setup_party(ctx, make_run, clock)
    ctx.fflogs = Budget(clock["now"], ctx, spent=1836)                   # 51 % of 3600
    prog_queue.enqueue_registration(ctx, char_named(ctx, "Char 1"))
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    at(clock, "2026-11-02T23:51")
    run_async(prog_queue.run_jobs(ctx))
    jobs = {r["reason"]: r["status"] for r in ctx.db.conn.execute("SELECT reason, status FROM prog_jobs").fetchall()}
    assert jobs["register"] == "queued" and scans == []
    assert ctx.fflogs.calls > 0                                          # party-end lookups still ran
    ctx.fflogs.spent, calls = 3300, ctx.fflogs.calls                     # 92 %: party-end lookups wait too
    at(clock, "2026-11-03T23:31")
    assert run_async(prog_queue.run_jobs(ctx)) == 0 and ctx.fflogs.calls == calls


def test_relink_inside_cache_makes_no_job(ctx, scans):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    char = char_named(ctx, "Ann Tank")
    ctx.db.save_scan(char["lodestone_id"], 900, None, NOW)
    from bot import characters as ch
    ch.delete_character(ctx.db, 7, char["id"], now=NOW)
    add_char(ctx, uid=8, name="Ann Tank", fflogs_id=900)                 # someone links it again (same Lodestone id)
    ctx.db.conn.execute("UPDATE characters SET lodestone_id = ? WHERE discord_id = '8'", (char["lodestone_id"],))
    ctx.db.conn.commit()
    assert prog_queue.enqueue_registration(ctx, char_named(ctx, "Ann Tank")) is None
    assert ctx.db.prog_job_counts() == {} and ctx.db.character_scan(char["lodestone_id"])["unlinked_utc"] is None


def test_no_scheduled_refresh_by_default(ctx):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=1, name="Ann Tank", fflogs_id=901)
    ctx.db.save_scan(char_named(ctx, "Ann Tank")["lodestone_id"], 901, None, NOW - timedelta(days=60))
    assert prog_queue.queue_refreshes(ctx) == 0 and ctx.db.prog_job_counts() == {}


def test_refreshes_are_queued_weekly_and_run_incrementally(ctx, scans, clock):
    synced(ctx)
    ctx.cfg["prog_refresh_days"] = 7
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=1, name="Ann Tank", fflogs_id=901)
    add_char(ctx, uid=2, name="Bo Heal", fflogs_id=902)
    ctx.db.save_scan(char_named(ctx, "Ann Tank")["lodestone_id"], 901, None, NOW - timedelta(days=8))
    ctx.db.save_scan(char_named(ctx, "Bo Heal")["lodestone_id"], 902, None, NOW - timedelta(days=2))
    assert prog_queue.queue_refreshes(ctx) == 1 and prog_queue.queue_refreshes(ctx) == 0
    run_async(prog_queue.run_jobs(ctx))
    assert scans == [("Ann Tank", True, True)]


def test_purge_cache_after_30_days(ctx):
    ctx.db.save_scan("GONE", None, None, NOW)
    ctx.db.mark_unlinked_if_orphaned("GONE", NOW - timedelta(days=31))
    ctx.db.save_scan("KEPT", None, None, NOW)
    ctx.db.mark_unlinked_if_orphaned("KEPT", NOW - timedelta(days=29))
    assert prog_queue.purge_cache(ctx) == 1
    assert ctx.db.character_scan("GONE") is None and ctx.db.character_scan("KEPT") is not None


def test_backfill_only_queues_characters_without_progress(ctx, scans):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=1, name="Ann Tank", fflogs_id=901)
    add_char(ctx, uid=2, name="Bo Heal", fflogs_id=902)
    prog_queue.enqueue_registration(ctx, char_named(ctx, "Ann Tank"))
    run_async(prog_queue.run_jobs(ctx))
    assert prog_queue.backfill(ctx) == 1                                 # only Bo Heal has nothing mapped
    assert prog_queue.backfill(ctx) == 0                                 # and not twice
    ctx.fflogs = None
    assert prog_queue.backfill(ctx) == 0 and prog_queue.enqueue_party_end(ctx, 1) == 0   # switched off without FFLogs


def test_a_party_that_ended_is_looked_up_after_the_delay_and_its_furthest_checkpoint_is_stored(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    party = ctx.db.party(pa)
    start = parse_iso(party["start_utc"])
    inside = ms(start + timedelta(minutes=20))
    before = ms(start - timedelta(hours=5))                              # an earlier night: not this party's
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside, UP_TO(5))]
    pulls["Char 8"] = [(inside, UP_TO(7)), (before, UP_TO(12))]          # one optimist: a single member cannot set it
    pulls["Char 7"] = [(before, UP_TO(15))]                              # only old logs: not counted for this party
    end(ctx, pa)
    assert prog_queue.enqueue_party_end(ctx, pa) == 1                    # one search for the party
    assert run_async(prog_queue.run_jobs(ctx)) == 0                      # the delay has not passed
    clock["now"] = clock["now"] + timedelta(minutes=16)
    ctx.now = lambda: clock["now"]
    assert run_async(prog_queue.run_jobs(ctx)) == 1
    row = ctx.db.party_fflogs(pa)
    assert (row["status"], row["reached_idx"], row["members_checked"], row["members_total"]) == ("checked", 5, 7, 8)
    for i in (1, 7):
        sc = progscore.get_scores(ctx.db, ctx.db.conn.execute("SELECT id FROM characters WHERE name = ?",
                                                              (f"Char {i}",)).fetchone()["id"], 1074)
        assert sc["confirmed_idx"] == (5 if i == 1 else 15)             # reached prog is updated for every member
    lodestone = ctx.db.conn.execute("SELECT lodestone_id FROM characters WHERE name = 'Char 1'").fetchone()[0]
    assert ctx.db.progress_of(lodestone)[1]["checkpoint_idx"] == 5       # the prog map follows party-end lookups


def test_party_end_adds_passes_from_scored_pulls(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    inside = ms(parse_iso(ctx.db.party(pa)["start_utc"]) + timedelta(minutes=20))
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside, UP_TO(4))]
    pulls["Char 1"] = [(inside, UP_TO(10))]                              # past Nails (5) and Gaols (9)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    clock["now"] = clock["now"] + timedelta(minutes=16)
    ctx.now = lambda: clock["now"]
    run_async(prog_queue.run_jobs(ctx))
    lodestone = ctx.db.conn.execute("SELECT lodestone_id FROM characters WHERE name = 'Char 1'").fetchone()[0]
    assert ctx.db.pass_pulls(lodestone, 1) == (None, {5: {("R", 0)}, 9: {("R", 0)}})
    other = ctx.db.conn.execute("SELECT lodestone_id FROM characters WHERE name = 'Char 2'").fetchone()[0]
    assert ctx.db.pass_pulls(other, 1) == (None, {})


def test_no_logs_are_retried_twice_and_then_recorded_as_missing(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    for minutes in (16, 121, 721):                                       # +15 min, then +2 h, then +12 h
        clock["now"] = clock["now"] + timedelta(minutes=minutes)
        ctx.now = lambda: clock["now"]
        run_async(prog_queue.run_jobs(ctx))
        if minutes != 721:
            assert ctx.db.party_fflogs(pa) is None and len(ctx.db.queued_prog_jobs_of_party(pa)) == 1
    row = ctx.db.party_fflogs(pa)
    assert row["status"] == "no_logs" and row["reached_idx"] is None
    assert ctx.db.prog_job_counts() == {"no_logs": 1}


def test_a_party_without_verified_characters_is_closed_straight_away(ctx, make_run, clock):
    synced(ctx)
    run, pa, _ = two_parties(ctx, make_run)
    at(clock, ENDED)
    ctx.fflogs = Logs(clock["now"], ctx)
    end(ctx, pa)
    assert prog_queue.enqueue_party_end(ctx, pa) == 0
    assert ctx.db.party_fflogs(pa)["status"] == "no_logs"


def test_players_answers_are_compared_with_fflogs_and_shown_to_organizers(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    start = parse_iso(ctx.db.party(pa)["start_utc"])
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(ms(start + timedelta(minutes=20)), UP_TO(5))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    clock["now"] = clock["now"] + timedelta(minutes=16)
    ctx.now = lambda: clock["now"]
    run_async(prog_queue.run_jobs(ctx))
    for who, idx in ((1, 8), (3, 8), (4, 5)):
        assert submit_furthest(ctx, who, pa, idx)[0]
    val = party_validation(ctx.db, pa)
    assert val["verdict"] == "players_higher" and val["answers"] == {5: "ok", 8: "high"}
    day = ctx.db.conn.execute("SELECT substr(s.slot_key, 1, 10) AS d FROM parties p JOIN slots s ON s.id = p.slot_id "
                              "WHERE p.id = ?", (pa,)).fetchone()["d"]
    row = next(r for r in run_async(collect(ctx, run, day)) if r["party"]["id"] == pa)
    text = detail_text(run, row)
    assert "🔎 FFLogs:" in text and "(8 of 8 members checked)" in text and "⚠ players said more than FFLogs shows" in text
    assert party_validation(ctx.db, pa)["fflogs"] == 5


def test_relink_restores_verified_prog_from_the_cache(ctx, scans):
    from bot import characters as ch
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    old = char_named(ctx, "Ann Tank")
    ctx.db.save_scan(old["lodestone_id"], 900, None, NOW)
    ctx.db.upsert_progress(old["lodestone_id"], 1, {"checkpoint_idx": 7}, NOW)
    ch.delete_character(ctx.db, 7, old["id"], now=NOW)
    ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, fflogs_id, verified_utc) "
                        "VALUES ('7', ?, 'Ann Tank', 'Exodus', 900, 'x')", (old["lodestone_id"],))
    ctx.db.conn.commit()
    new = char_named(ctx, "Ann Tank")
    assert prog_queue.enqueue_registration(ctx, new) is None
    assert progscore.get_scores(ctx.db, new["id"], 1074)["confirmed_idx"] == 7


def test_relink_without_a_real_scan_registers(ctx, scans):
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    char = char_named(ctx, "Ann Tank")
    ctx.db.upsert_progress(char["lodestone_id"], 1, {"checkpoint_idx": 3}, NOW)   # party-end progress only
    from bot import characters as ch
    ch.delete_character(ctx.db, 7, char["id"], now=NOW)                  # the unlink creates a scan row
    add_char(ctx, uid=8, name="Ann Tank", fflogs_id=900)
    ctx.db.conn.execute("UPDATE characters SET lodestone_id = ? WHERE discord_id = '8'", (char["lodestone_id"],))
    ctx.db.conn.commit()
    assert prog_queue.enqueue_registration(ctx, char_named(ctx, "Ann Tank")) is not None


def test_feedback_prog_warns_while_a_check_is_queued(ctx, scans, clock):
    from bot.prog_check import report_lines
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=1, name="Bo Heal", fflogs_id=901)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ctx.db.upsert_player(7, "Ann", prog_index=3, fight_id=1, now=NOW)
    fight = ctx.db.fights()[0]
    text = lambda: "\n".join(report_lines(ctx, 7, fight, 100))                          # noqa: E731
    assert "queued" not in text()
    prog_queue.enqueue_registration(ctx, char_named(ctx, "Bo Heal"))
    prog_queue.enqueue_registration(ctx, char_named(ctx, "Ann Tank"))
    assert "⏳ FFLogs check queued for Ann Tank" in text() and "full read, 1 ahead in the queue" in text()
    ctx.fflogs.fail = True
    run_async(prog_queue.run_jobs(ctx))                                            # Bo's job fails and waits
    assert "0 ahead" in text()
    ctx.fflogs.fail = False
    clock["now"] = NOW + timedelta(minutes=11)
    ctx.now = lambda: clock["now"]
    run_async(prog_queue.run_jobs(ctx))
    run_async(prog_queue.run_jobs(ctx))
    assert "queued" not in text()
    ctx.db.enqueue_prog_job(char_named(ctx, "Ann Tank")["id"], "party_end", ctx.now(), ctx.now(), fight_id=fight["id"])
    assert "(party that ended" in text()


def test_a_late_real_end_searches_the_party_again_up_to_it(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    inside = ms(parse_iso(ctx.db.party(pa)["start_utc"]) + timedelta(minutes=20))
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside, UP_TO(5))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    clock["now"] = clock["now"] + timedelta(minutes=16)
    ctx.now = lambda: clock["now"]
    run_async(prog_queue.run_jobs(ctx))                                  # the search ran with the old window
    assert ctx.db.conn.execute("SELECT COUNT(*) FROM prog_jobs WHERE status = 'queued'").fetchone()[0] == 0
    ctx.db.set_party_finished(pa, clock["now"], 150)
    assert prog_queue.party_finished(ctx, pa) == 1                       # searched again...
    assert prog_queue.party_finished(ctx, pa) == 0                       # ...once
    queued = ctx.db.conn.execute("SELECT window_end_utc FROM prog_jobs WHERE status = 'queued' AND party_id = ?",
                                 (pa,)).fetchall()
    want = iso(clock["now"] + timedelta(minutes=ctx.cfg.get("prog_window_margin_minutes", 30)))
    assert [r["window_end_utc"] for r in queued] == [want]


def ran_once(ctx, clock, pulls, pa, reached):
    """The party ended automatically; every member's lookup ran and found pulls up to `reached` 20 min in."""
    inside = ms(parse_iso(ctx.db.party(pa)["start_utc"]) + timedelta(minutes=20))
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside, UP_TO(reached))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    later(ctx, clock, 16)
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa)["reached_idx"] == reached


def later(ctx, clock, minutes):
    clock["now"] = clock["now"] + timedelta(minutes=minutes)
    ctx.now = lambda: clock["now"]


def test_the_search_after_a_real_end_finds_what_they_played_after_the_automatic_end(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ran_once(ctx, clock, pulls, pa, 3)
    late = ms(clock["now"] - timedelta(minutes=5))                    # they kept going after the automatic end
    for i in range(1, 9):
        pulls[f"Char {i}"] = pulls[f"Char {i}"] + [(late, UP_TO(6))]
    ctx.db.set_party_finished(pa, clock["now"], 150)
    prog_queue.party_finished(ctx, pa)
    later(ctx, clock, 16)
    assert len(ctx.db.due_prog_jobs("party_end", ctx.now(), 8)) == 1
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa)["reached_idx"] == 6


def test_a_waiting_search_survives_its_lead_character_being_unlinked(ctx, make_run, clock, pulls):
    """The search waits under one member's character; unlinking it must not drop the party's whole search."""
    from bot import characters as ch
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside(ctx, pa), UP_TO(5))]
    end(ctx, pa)
    assert prog_queue.enqueue_party_end(ctx, pa) == 1
    lead = ctx.db.character(ctx.db.prog_job(ctx.db.queued_prog_jobs_of_party(pa)[0]["id"])["character_id"])
    assert ch.delete_character(ctx.db, lead["discord_id"], lead["id"], ctx.now())
    assert len(ctx.db.queued_prog_jobs_of_party(pa)) == 1
    due(ctx, clock, 16)
    assert ctx.db.party_fflogs(pa)["status"] == "checked"


def test_a_rate_limited_search_waits_without_counting_towards_giving_up(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    limited = FFLogsError("HTTP 429 from FFLogs (rate limited)")
    limited.rate_limited = True
    ctx.fflogs.fail = limited
    due(ctx, clock, 16)
    job = ctx.db.prog_job(ctx.db.queued_prog_jobs_of_party(pa)[0]["id"])
    assert job["errors"] == 0 and parse_iso(job["due_utc"]) > clock["now"] and "429" in job["last_error"]


def test_a_lookup_given_up_on_is_not_run(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    job = ctx.db.due_prog_jobs("party_end", ctx.now() + timedelta(hours=1), 1)[0]
    ctx.db.finish_prog_job(job["id"], "no_logs", ctx.now())
    calls = ctx.fflogs.calls
    run_async(prog_queue.run_job(ctx, job))                           # a stale row from the same minute
    assert ctx.fflogs.calls == calls and ctx.db.prog_job(job["id"])["status"] == "no_logs"


def test_a_quick_real_end_delays_the_waiting_lookups(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)                             # due 15 minutes after the automatic end
    later(ctx, clock, 14)
    ctx.db.set_party_finished(pa, clock["now"], 150)
    prog_queue.party_finished(ctx, pa)
    want = iso(clock["now"] + timedelta(minutes=ctx.cfg.get("prog_party_delay_minutes", 15)))
    assert {j["due_utc"] for j in ctx.db.conn.execute("SELECT due_utc FROM prog_jobs WHERE party_id = ?", (pa,))} == {want}


def test_a_late_we_started_still_searches_from_the_slot_start(ctx, make_run, clock):
    run, pa, _ = setup_party(ctx, make_run, clock)
    slot_start = parse_iso(ctx.db.party(pa)["start_utc"])
    ctx.db.set_party_started(pa, slot_start + timedelta(minutes=60))  # pressed an hour in
    lo, _ = prog_queue.party_window(ctx, ctx.db.party(pa))
    assert lo == slot_start - timedelta(minutes=ctx.cfg.get("prog_window_margin_minutes", 30))


def test_back_to_back_parties_with_a_shared_player_do_not_share_their_margins(ctx, make_run, clock):
    run, pa, pb = setup_party(ctx, make_run, clock)                  # pa at 17:00 Eastern, pb at 20:00
    ctx.db.conn.execute("UPDATE party_members SET discord_id = '1' WHERE party_id = ? AND discord_id = '9'", (pb,))
    ctx.db.conn.commit()
    sa, sb = (parse_iso(ctx.db.party(p)["start_utc"]) for p in (pa, pb))
    ctx.db.set_party_started(pa, sa + timedelta(minutes=100))        # ends automatically at sb + 10
    ctx.db.set_party_started(pb, sb + timedelta(minutes=20))
    a_end = sb + timedelta(minutes=10)
    assert ctx.db.end_party(pa, a_end, "auto", 90)
    assert prog_queue.party_window(ctx, ctx.db.party(pa))[1] == sb + timedelta(minutes=20)   # up to B's start
    assert prog_queue.party_window(ctx, ctx.db.party(pb))[0] == a_end                       # from A's end


def test_undo_drops_the_partys_lookups_and_result(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ran_once(ctx, clock, pulls, pa, 3)
    ctx.db.conn.execute("UPDATE prog_jobs SET status = 'queued' WHERE id = (SELECT MIN(id) FROM prog_jobs)")
    ctx.db.conn.commit()                                              # one still waiting for a retry
    assert ctx.db.undo_end_party(pa, ctx.now(), 500)
    assert ctx.db.queued_prog_jobs_of_party(pa) == [] and ctx.db.party_fflogs(pa) is None


class Notices:
    """The organizers' channel: records what the bot posts there."""
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append({"content": content, **kw})
        return type("Msg", (), {"id": 9100 + len(self.sent)})()


@pytest.fixture
def notices(ctx):
    chan = Notices()
    ctx.cfg["reminder_channel_id"] = 77
    ctx.cfg["home_guild_id"] = 100

    async def get_channel(cid):
        return chan
    ctx.get_channel = get_channel
    return chan


def notice_buttons(post):
    return [c.item.custom_id for c in post["view"].children]


def test_organizers_get_the_logs_and_the_thread_without_a_ping(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE parties SET thread_id = '4242' WHERE id = ?", (pa,))
    ctx.db.conn.commit()
    ran_once(ctx, clock, pulls, pa, 3)
    run_async(prog_queue.run_jobs(ctx))                                   # the next minute posts it
    run_async(prog_queue.run_jobs(ctx))
    assert len(notices.sent) == 1
    post = notices.sent[0]
    assert "<https://www.fflogs.com/reports/R>" in post["content"]       # the fake's report code
    assert "<#4242>" in post["content"] and run["name"] in post["content"]
    assert post["allowed_mentions"].roles is False and post["allowed_mentions"].users is False
    assert notice_buttons(post) == [f"ffok:{pa}", f"ffbad:{pa}", f"fflink:{pa}"]


def test_organizers_confirm_or_reject_what_fflogs_found(ctx, make_run, clock, pulls, notices):
    from bot import fflogs_views
    from conftest import organizer, player
    run, pa, _ = setup_party(ctx, make_run, clock)
    ran_once(ctx, clock, pulls, pa, 3)
    it = player(3)
    run_async(fflogs_views.set_verdict(ctx, it, pa, "correct"))
    assert "organizers" in it.text and ctx.db.party_fflogs(pa)["verdict"] is None
    it = organizer(user_id=500)
    run_async(fflogs_views.set_verdict(ctx, it, pa, "correct"))
    row = ctx.db.party_fflogs(pa)
    assert (row["verdict"], row["verdict_by"]) == ("correct", "500") and row["verdict_utc"]
    assert "✅ Confirmed by <@500>" in it.response.edits[0]["content"]
    run_async(fflogs_views.set_verdict(ctx, organizer(user_id=501), pa, "wrong"))      # a change of mind is kept
    assert ctx.db.party_fflogs(pa)["verdict"] == "wrong"


def test_a_new_search_needs_a_new_check(ctx, make_run, clock, pulls, notices):
    from bot import fflogs_views
    from conftest import organizer
    run, pa, _ = setup_party(ctx, make_run, clock)
    ran_once(ctx, clock, pulls, pa, 3)
    run_async(fflogs_views.set_verdict(ctx, organizer(user_id=500), pa, "correct"))
    ctx.db.set_party_finished(pa, clock["now"], 150)
    prog_queue.party_finished(ctx, pa)
    later(ctx, clock, 16)
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa)["verdict"] is None


def test_nothing_found_is_reported_and_a_log_can_be_added_by_hand(ctx, make_run, clock, notices):
    from bot import fflogs_views
    from conftest import organizer
    from test_votes import two_parties as parties_without_characters
    synced(ctx)
    run, pa, _ = parties_without_characters(ctx, make_run)
    at(clock, ENDED)
    ctx.fflogs = ReportLogs(clock["now"], ctx)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)                                 # nobody has a character: nothing to look up
    run_async(prog_queue.run_jobs(ctx))
    post = notices.sent[0]
    assert "found no logs" in post["content"] and notice_buttons(post) == [f"fflink:{pa}"]
    it = organizer(user_id=500)
    run_async(fflogs_views.add_link(ctx, it, pa, "not a link"))
    assert "fflogs.com/reports" in it.text and ctx.db.party_fflogs(pa)["manual_link"] is None
    it = organizer(user_id=500)
    ctx.fflogs.report = linked_report(ctx, pa, ["Some Player"])
    run_async(fflogs_views.add_link(ctx, it, pa, " https://www.fflogs.com/reports/AbC123#fight=5 "))
    row = ctx.db.party_fflogs(pa)
    assert (row["manual_link"], row["manual_by"]) == ("https://www.fflogs.com/reports/AbC123#fight=5", "500")
    assert "added by hand by <@500>" in it.response.edits[0]["content"]


class ReportLogs(Logs):
    """Logs that can also open one report (the link an organizer gave): `report` is its reportData, or None
    when FFLogs refuses it."""
    report = None

    async def query(self, q, v):
        if "reportData" in q:
            self.calls += 1
            if self.report is None:
                raise FFLogsError("You do not have permission to view this report.")
            return {"reportData": {"report": self.report}}
        return await super().query(q, v)


def linked_report(ctx, pa, names, minutes_in=20, encounter=None):
    """A report with one pull of the run's fight `minutes_in` after the slot's start, with these players in it."""
    from bot import prog_scorer as ps
    party = ctx.db.party(pa)
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(ctx.db.run(party["run_id"])["fight_id"]))
    start = ms(parse_iso(party["start_utc"]))
    return {"startTime": start, "fights": [{"id": 1, "name": "x", "startTime": minutes_in * 60000, "endTime": 0,
                                            "kill": False, "encounterID": encounter or ps.resolve_encounter(doc, None),
                                            "friendlyPlayers": list(range(1, len(names) + 1))}],
            "masterData": {"actors": [{"id": i, "name": n, "type": "Player", "subType": "Paladin"}
                                      for i, n in enumerate(names, 1)], "abilities": []}}


def nothing_found(ctx, make_run, clock):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.fflogs = ReportLogs(clock["now"], ctx)
    end(ctx, pa)
    ctx.db.set_party_fflogs(pa, "no_logs", None, 0, 8, ctx.now())
    return pa


def link(ctx, pa, url="https://www.fflogs.com/reports/AbC123"):
    from bot import fflogs_views
    from conftest import organizer
    it = organizer(user_id=500)
    run_async(fflogs_views.add_link(ctx, it, pa, url))
    return it


def test_a_hand_given_log_is_read_for_the_members_in_it_and_updates_the_result(ctx, make_run, clock, pulls, notices):
    pa = nothing_found(ctx, make_run, clock)
    ctx.fflogs.report = linked_report(ctx, pa, ["Char 1", "Char 2", "Someone Else"])
    inside = ms(parse_iso(ctx.db.party(pa)["start_utc"]) + timedelta(minutes=20))
    pulls["Char 1"] = pulls["Char 2"] = [(inside, UP_TO(4))]
    it = link(ctx, pa)
    row = ctx.db.party_fflogs(pa)
    assert row["manual_link"] and row["manual_check"] == "checking"
    jobs = ctx.db.conn.execute("SELECT character_id, report_code FROM prog_jobs WHERE status = 'queued'").fetchall()
    assert {j["report_code"] for j in jobs} == {"AbC123"} and len(jobs) == 2
    assert "2 of the party's linked characters" in it.text
    run_async(prog_queue.run_jobs(ctx))
    row = ctx.db.party_fflogs(pa)
    assert (row["status"], row["reached_idx"], row["manual_check"]) == ("checked", 4, "ok")
    assert row["manual_link"] == "https://www.fflogs.com/reports/AbC123"           # still on record as given by hand
    run_async(prog_queue.run_jobs(ctx))
    assert "reached" in notices.sent[-1]["content"] and "added by hand" in notices.sent[-1]["content"]


def test_a_hand_given_log_of_another_fight_or_time_or_unreadable_is_refused(ctx, make_run, clock, pulls):
    pa = nothing_found(ctx, make_run, clock)
    ctx.fflogs.report = linked_report(ctx, pa, ["Char 1"], encounter=99999)
    assert "no pulls of" in link(ctx, pa).text
    ctx.fflogs.report = linked_report(ctx, pa, ["Char 1"], minutes_in=60 * 9)
    assert "not during this party" in link(ctx, pa).text
    ctx.fflogs.report = None
    assert "couldn't open" in link(ctx, pa).text
    assert ctx.db.party_fflogs(pa)["manual_link"] is None


def test_a_hand_given_log_without_linked_characters_is_kept_as_unconfirmed(ctx, make_run, clock, pulls):
    pa = nothing_found(ctx, make_run, clock)
    ctx.fflogs.report = linked_report(ctx, pa, ["Nobody We Know"])
    it = link(ctx, pa)
    row = ctx.db.party_fflogs(pa)
    assert row["manual_link"] and row["manual_check"] == "unconfirmed" and "none of the party" in it.text
    assert ctx.db.conn.execute("SELECT COUNT(*) FROM prog_jobs WHERE status = 'queued'").fetchone()[0] == 0


def test_feedback_prog_queues_a_recheck_when_fflogs_data_is_stale(ctx, scans, clock):
    """Scored with older prog points → a full read again; only old → the usual incremental refresh; fresh → nothing."""
    from bot import handlers
    from conftest import organizer
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ann = char_named(ctx, "Ann Tank")
    fight = ctx.db.fights()[0]
    doc = progscore.load_doc(ctx.cfg, fight)
    jobs = lambda: [j["reason"] for j in ctx.db.queued_prog_jobs_of_player(7)]      # noqa: E731
    member = type("M", (), {"id": 7})()

    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], make_state(doc, [[0, 1]]), NOW - timedelta(hours=2))
    it = organizer()
    run_async(handlers.prog_check(ctx, it, member, None))
    assert jobs() == []                                                             # fresh: nothing to do

    old = {**make_state(doc, [[0, 1]]), "points_hash": "made-with-older-points"}
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], old, NOW - timedelta(hours=2))
    it = organizer()
    run_async(handlers.prog_check(ctx, it, member, None))
    assert jobs() == ["register"]
    assert "scored with older prog points" in it.text and "⏳ FFLogs check queued for Ann Tank" in it.text
    run_async(handlers.prog_check(ctx, organizer(), member, None))
    assert jobs() == ["register"]                                                   # never queued twice

    ctx.db.conn.execute("UPDATE prog_jobs SET status = 'done'")
    ctx.db.conn.commit()
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], make_state(doc, [[0, 1]]), NOW - timedelta(days=10))
    run_async(handlers.prog_check(ctx, organizer(), member, None))
    assert jobs() == ["refresh"]

    ctx.db.conn.execute("UPDATE prog_jobs SET status = 'done'")
    ctx.db.conn.commit()
    ctx.fflogs = None                                                               # FFLogs off: show, don't queue
    run_async(handlers.prog_check(ctx, organizer(), member, None))
    assert jobs() == []


def test_a_full_read_that_found_nothing_new_is_not_queued_again_every_look(ctx, scans, clock):
    from bot.prog_check import queue_rechecks
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ann = char_named(ctx, "Ann Tank")
    fight = ctx.db.fights()[0]
    doc = progscore.load_doc(ctx.cfg, fight)
    old = {**make_state(doc, [[0, 1]]), "points_hash": "made-with-older-points"}
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], old, NOW - timedelta(hours=2))
    assert queue_rechecks(ctx, 7, fight) == {"Ann Tank": "register"}
    job = ctx.db.queued_prog_jobs_of_player(7)[0]
    ctx.db.finish_prog_job(job["id"], "done", NOW - timedelta(hours=1))        # it ran, the old scores stayed
    assert queue_rechecks(ctx, 7, fight) == {}


def test_opening_the_signup_queues_a_recheck_of_stale_fflogs_data(ctx, scans, clock, make_run):
    """Signing up uses FFLogs prog (the export's verified_prog), so stale data gets looked at again then too."""
    from bot import handlers
    from conftest import player
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    run = make_run()
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ann = char_named(ctx, "Ann Tank")
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(run["fight_id"]))
    old = {**make_state(doc, [[0, 1]]), "points_hash": "made-with-older-points"}
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], old, NOW - timedelta(hours=2))
    it = player(7, "Ann")
    run_async(handlers.availability(ctx, it))
    assert it.response.sent and it.response.sent[0]["view"] is not None             # the menu opened as usual
    assert [j["reason"] for j in ctx.db.queued_prog_jobs_of_player(7)] == ["register"]


def test_a_failing_recheck_never_blocks_the_signup(ctx, make_run, monkeypatch):
    from bot import handlers, prog_check
    from conftest import player
    make_run()
    monkeypatch.setattr(prog_check, "queue_rechecks", lambda *a: 1 / 0)
    it = player(7, "Ann")
    run_async(handlers.availability(ctx, it))
    assert it.response.sent and it.response.sent[0]["view"] is not None


def test_old_data_is_not_refreshed_again_while_the_last_refresh_is_recent(ctx, scans, clock):
    """A refresh that found no new pulls leaves the scores' dates alone; it still counts as a recent look."""
    from bot.prog_check import queue_rechecks
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ann = char_named(ctx, "Ann Tank")
    fight = ctx.db.fights()[0]
    doc = progscore.load_doc(ctx.cfg, fight)
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], make_state(doc, [[0, 1]]), NOW - timedelta(days=10))
    assert queue_rechecks(ctx, 7, fight) == {"Ann Tank": "refresh"}
    ctx.db.finish_prog_job(ctx.db.queued_prog_jobs_of_player(7)[0]["id"], "done", NOW - timedelta(hours=1))
    assert queue_rechecks(ctx, 7, fight) == {}


def test_signed_up_players_are_rechecked_at_start_and_when_the_prog_points_change(ctx, scans, clock, make_run,
                                                                                  tmp_path):
    import json, shutil
    from pathlib import Path
    ROOT = Path(__file__).resolve().parent.parent
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    shutil.copy(REAL_POINTS_DIR / "UWU.json", tmp_path / "UWU.json")
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    run = make_run()
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(run["fight_id"]))
    for uid, name in ((7, "Ann Tank"), (8, "Bo Heal")):
        add_char(ctx, uid=uid, name=name, fflogs_id=900 + uid)
        old = {**make_state(doc, [[0, 1]]), "points_hash": "made-with-older-points"}
        progscore.save_state(ctx.db, char_named(ctx, name)["id"], doc["encounter_id"], old, NOW - timedelta(hours=2))
    key = ctx.db.run_slots(run["id"])[0]["slot_key"]
    ctx.db.set_day_availability(run["id"], 7, key[:10], [key])                    # Ann signed up, Bo did not
    assert [n for _, n, _ in prog_queue.watch_prog_points(ctx)] == ["Ann Tank"]   # first pass: the bot just started
    assert ctx.db.queued_prog_jobs_of_player(8) == []
    ctx.db.conn.execute("UPDATE prog_jobs SET status = 'failed'")
    ctx.db.conn.commit()
    assert prog_queue.watch_prog_points(ctx) == []                                 # file unchanged: nothing
    raw = json.loads((tmp_path / "UWU.json").read_text())
    raw["points"][1]["conditions"][0]["nth"] = 9                                   # an edit to a condition
    (tmp_path / "UWU.json").write_text(json.dumps(raw))
    assert [n for _, n, _ in prog_queue.watch_prog_points(ctx)] == ["Ann Tank"]
    assert prog_queue.watch_prog_points(ctx) == []


def test_an_edited_prog_point_file_is_synced_without_a_restart(ctx, clock, tmp_path):
    """Seating and scoring use the file's numbers: the stored checkpoints follow an edit within a minute."""
    import json, shutil
    shutil.copy(REAL_POINTS_DIR / "UWU.json", tmp_path / "UWU.json")
    ctx.cfg["prog_points_dir"] = str(tmp_path)
    progscore.sync_fights(ctx.db, tmp_path)
    fight = next(f for f in ctx.db.fights() if (f["short_name"] or "") == "UWU")
    prog_queue.watch_prog_points(ctx)                                             # first pass: remembers the files
    raw = json.loads((tmp_path / "UWU.json").read_text())
    raw["points"].insert(1, {**raw["points"][1], "name": "A new point"})
    for i, p in enumerate(raw["points"]):                                         # the editor renumbers
        if "idx" in p:
            p["idx"] = i
    (tmp_path / "UWU.json").write_text(json.dumps(raw))
    prog_queue.watch_prog_points(ctx)
    assert progscore.checkpoints_match(ctx.db, fight["id"], progscore.load_doc(ctx.cfg, fight))
    assert "A new point" in [c["name"] for c in ctx.db.checkpoints(fight["id"])]


def test_rechecks_are_logged_and_debug_recheck_explains_each_character(ctx, scans, clock, make_run, caplog):
    import logging
    from bot import handlers
    from conftest import organizer
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    run = make_run()
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(run["fight_id"]))
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    add_char(ctx, uid=7, name="Ann Alt", fflogs_id=901)
    old = {**make_state(doc, [[0, 1]]), "points_hash": "made-with-older-points"}
    progscore.save_state(ctx.db, char_named(ctx, "Ann Tank")["id"], doc["encounter_id"], old, NOW - timedelta(hours=2))
    progscore.save_state(ctx.db, char_named(ctx, "Ann Alt")["id"], doc["encounter_id"], make_state(doc, [[0]]),
                         NOW - timedelta(hours=2))
    member = type("M", (), {"id": 7, "display_name": "Ann"})()
    with caplog.at_level(logging.INFO, logger="raidbot"):
        it = organizer()
        run_async(handlers.debug_recheck(ctx, it, member, None))
    assert "Ann Tank" in it.text and "full read" in it.text and "older prog points" in it.text
    assert "Ann Alt" in it.text and "not queued" in it.text and "up to date" in it.text
    assert any("FFLogs recheck queued for Ann Tank" in r.message and "debug" in r.message for r in caplog.records)
    it = organizer()
    run_async(handlers.debug_recheck(ctx, it, member, None))
    assert "a lookup is already waiting" in it.text

    key = ctx.db.run_slots(run["id"])[0]["slot_key"]
    ctx.db.set_day_availability(run["id"], 7, key[:10], [key])
    ctx.db.conn.execute("UPDATE prog_jobs SET status = 'failed'")
    ctx.db.conn.commit()
    with caplog.at_level(logging.INFO, logger="raidbot"):
        it = organizer()
        run_async(handlers.debug_recheck(ctx, it, None, None))                     # no member: the pass, now
    assert "1 signed-up player" in it.text and "queued 1" in it.text and "Ann Tank" in it.text
    assert any("signup recheck" in r.message for r in caplog.records)


def test_debug_recheck_is_for_organizers_only(ctx, make_run):
    from bot import handlers
    from conftest import player
    make_run()
    ctx.fflogs = Logs(NOW, ctx)
    it = player(5)
    run_async(handlers.debug_recheck(ctx, it, None, None))
    assert "Only organizers" in it.text and ctx.db.conn.execute("SELECT count(*) AS n FROM prog_jobs").fetchone()["n"] == 0


def test_older_points_are_seen_on_the_map_row_even_after_a_refresh_rewrote_the_scores(ctx, scans, clock):
    """A refresh (or any lookup) rebuilds prog_scores' state with the current points; the map row keeps the points its
    checkpoint was scored with, so the inflated reach still gets its full read."""
    from bot.prog_check import recheck_plan
    from bot import progpoints
    synced(ctx)
    ctx.fflogs = Logs(NOW, ctx)
    add_char(ctx, uid=7, name="Ann Tank", fflogs_id=900)
    ann = char_named(ctx, "Ann Tank")
    fight = ctx.db.fights()[0]
    doc = progscore.load_doc(ctx.cfg, fight)
    progscore.save_state(ctx.db, ann["id"], doc["encounter_id"], make_state(doc, [[0, 1]]), NOW - timedelta(hours=2))
    ctx.db.upsert_progress(ann["lodestone_id"], fight["id"], {"checkpoint_idx": 7}, NOW, points_hash="older", full=True)
    [(_, reason, why)] = recheck_plan(ctx, 7, fight)
    assert (reason, why) == ("register", "scored with older prog points")
    ctx.db.upsert_progress(ann["lodestone_id"], fight["id"], {"kills": 0}, NOW, points_hash=progpoints.fingerprint(doc),
                           full=True)
    [(_, reason, _)] = recheck_plan(ctx, 7, fight)
    assert reason is None


def test_a_failing_recheck_never_blocks_the_feedback_prog_report(ctx, make_run, monkeypatch):
    from bot import handlers, prog_check
    from conftest import organizer
    make_run()
    monkeypatch.setattr(prog_check, "queue_rechecks", lambda *a, **k: 1 / 0)
    it = organizer()
    run_async(handlers.prog_check(ctx, it, type("M", (), {"id": 7})(), None))
    assert "Selected:" in it.text


# ---------------------------------------------------------------- the party search (one search per party)

def due(ctx, clock, minutes=16):
    clock["now"] = clock["now"] + timedelta(minutes=minutes)
    ctx.now = lambda: clock["now"]
    return run_async(prog_queue.run_jobs(ctx))


def inside(ctx, pid, minutes=20):
    return ms(parse_iso(ctx.db.party(pid)["start_utc"]) + timedelta(minutes=minutes))


def test_one_member_finds_the_report_and_everyone_is_scored_from_it(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside(ctx, pa), UP_TO(5))]
    end(ctx, pa)
    assert prog_queue.enqueue_party_end(ctx, pa) == 1                    # one search for the party
    assert due(ctx, clock) == 1
    assert len(ctx.fflogs.asked) == 1                                    # one report list, not eight
    row = ctx.db.party_fflogs(pa)
    assert (row["status"], row["reached_idx"], row["members_checked"]) == ("checked", 5, 8)


def test_the_member_found_most_often_is_tried_first(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside(ctx, pa), UP_TO(5))]
    for _ in range(3):
        ctx.db.count_fflogs_find(char_named(ctx, "Char 1")["lodestone_id"], False, NOW)
        ctx.db.count_fflogs_find(char_named(ctx, "Char 6")["lodestone_id"], True, NOW)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    due(ctx, clock)
    assert ctx.fflogs.asked == ["Char 6"]


def test_a_member_fflogs_does_not_know_is_passed_over_not_retried(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(2, 9):
        pulls[f"Char {i}"] = [(inside(ctx, pa), UP_TO(5))]
    ctx.db.count_fflogs_find(char_named(ctx, "Char 1")["lodestone_id"], True, NOW)     # tried first
    ctx.fflogs.unknown = {"Char 1"}
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    due(ctx, clock)
    assert ctx.fflogs.asked[:2] == ["Char 1", "Char 2"]
    assert ctx.db.party_fflogs(pa)["status"] == "checked"
    stats = ctx.db.fflogs_find_stats([char_named(ctx, "Char 1")["lodestone_id"]])
    assert stats[char_named(ctx, "Char 1")["lodestone_id"]] == (2, 1)    # (tried, found)


def add_alt(ctx, uid, name, fflogs_id):
    with ctx.db.conn:
        ctx.db.conn.execute("INSERT INTO characters (discord_id, lodestone_id, name, world, fflogs_id, verified_utc) "
                            "VALUES (?, ?, ?, 'Gilgamesh', ?, ?)", (str(uid), f"L{fflogs_id}", name, fflogs_id, iso(NOW)))


def test_alts_are_tried_when_nobody_brought_has_logs(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_alt(ctx, 3, "Alt Three", 3003)
    pulls["Alt Three"] = [(inside(ctx, pa), UP_TO(6))]
    pulls["Char 5"] = [(inside(ctx, pa), UP_TO(6))]                     # in the alt's report, under their own name
    ctx.fflogs.unknown = {f"Char {i}" for i in range(1, 9)}             # nobody's own character turns anything up
    pulls.players = ["Alt Three", "Char 1", "Char 2", "Char 4", "Char 5"]  # enough of the party to be its report
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    due(ctx, clock)
    assert "Alt Three" in ctx.fflogs.asked
    row = ctx.db.party_fflogs(pa)
    assert row["status"] == "checked" and row["reached_idx"] == 6


def test_alts_are_not_tried_when_the_budget_is_needed_for_waiting_parties(ctx, make_run, clock, pulls):
    run, pa, pb = setup_party(ctx, make_run, clock)
    ctx.fflogs = Budget(clock["now"], ctx, spent=3200)                   # of 3600: 40 left, two parties need 60
    for i in range(9, 17):
        add_char(ctx, uid=i, name=f"Char {i}", fflogs_id=1000 + i)      # the other party has a search waiting too
    add_alt(ctx, 3, "Alt Three", 3003)
    pulls["Alt Three"] = [(inside(ctx, pa), UP_TO(6))]
    end(ctx, pa)
    end(ctx, pb)
    prog_queue.enqueue_party_end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pb)
    due(ctx, clock)
    assert "Alt Three" not in ctx.fflogs.asked


def test_nothing_found_waits_for_uploads_then_is_marked_not_found(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    for minutes in (16, 121, 721):
        due(ctx, clock, minutes)
    assert ctx.db.party_fflogs(pa)["status"] == "no_logs"
    assert ctx.db.queued_prog_jobs_of_party(pa) == []


def test_fflogs_trouble_is_retried_with_growing_waits_and_then_given_up(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.cfg["prog_job_max_errors"] = 3
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    ctx.fflogs.fail = True
    for minutes in (16, 11, 21, 31):
        due(ctx, clock, minutes)
    assert ctx.db.queued_prog_jobs_of_party(pa) == []
    assert ctx.db.party_fflogs(pa)["status"] == "no_logs"


def test_a_party_that_fails_to_finalize_does_not_stop_the_tick(ctx, make_run, clock, pulls, monkeypatch):
    run, pa, _ = setup_party(ctx, make_run, clock)
    start = parse_iso(ctx.db.party(pa)["start_utc"])
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(ms(start + timedelta(minutes=20)), UP_TO(5))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    job = ctx.db.conn.execute("SELECT * FROM prog_jobs WHERE party_id = ?", (pa,)).fetchone()

    def broken(ctx_, party_id):
        raise RuntimeError("run deleted meanwhile")
    monkeypatch.setattr(prog_queue, "finalize_party", broken)
    clock["now"] = clock["now"] + timedelta(minutes=16)
    ctx.now = lambda: clock["now"]
    assert run_async(prog_queue.run_job(ctx, job)) is True                 # the tick goes on to the next job


# ---------------------------------------------------------------- party-end search log

def search_log(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("party-end search")]


def test_the_party_end_search_logs_what_it_found(ctx, make_run, clock, pulls, caplog):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(inside(ctx, pa), UP_TO(5))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    with caplog.at_level(logging.INFO, logger="raidbot"):
        due(ctx, clock)
    lines = search_log(caplog)
    assert any(f"party {pa} " in s and "found report" in s and "Char 1" in s for s in lines), lines
    assert any(f"party {pa} " in s and "reached checkpoint 5" in s and "8 of 8 members" in s for s in lines), lines


def test_the_party_end_search_logs_waiting_and_giving_up(ctx, make_run, clock, pulls, caplog):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    with caplog.at_level(logging.INFO, logger="raidbot"):
        for minutes in (16, 121, 721):
            due(ctx, clock, minutes)
    lines = search_log(caplog)
    assert any("nothing in the slot window yet" in s and "again in 120 minutes" in s for s in lines), lines
    assert any(f"party {pa} " in s and "no logs found" in s for s in lines), lines


def test_the_party_end_search_logs_alts_skipped_for_the_budget(ctx, make_run, clock, pulls, caplog):
    run, pa, pb = setup_party(ctx, make_run, clock)
    ctx.fflogs = Budget(clock["now"], ctx, spent=3200)
    for i in range(9, 17):
        add_char(ctx, uid=i, name=f"Char {i}", fflogs_id=1000 + i)
    add_alt(ctx, 3, "Alt Three", 3003)
    end(ctx, pa)
    end(ctx, pb)
    prog_queue.enqueue_party_end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pb)
    with caplog.at_level(logging.INFO, logger="raidbot"):
        due(ctx, clock)
    assert any(f"party {pa} " in s and "alt(s) skipped" in s for s in search_log(caplog)), search_log(caplog)


# ---------------------------------------------------------------- how sure: expected players in the log

def _search(ctx, clock, pa):
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    later(ctx, clock, 16)
    run_async(prog_queue.run_jobs(ctx))
    return ctx.db.party_fflogs(pa)


def _inside(ctx, pa):
    return ms(parse_iso(ctx.db.party(pa)["start_utc"]) + timedelta(minutes=20))


def test_a_report_with_too_few_expected_players_is_not_the_partys(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls.players = ["Char 1", "Char 2", "Char 3", "Someone Else"]          # another group with 3 of ours
    assert _search(ctx, clock, pa) is None                                  # not this party's: searched again later
    assert len(ctx.db.queued_prog_jobs_of_party(pa)) == 1
    for i in range(1, 9):
        assert progscore.get_scores(ctx.db, char_named(ctx, f"Char {i}")["id"], 1074) is None   # nobody scored on it


def test_four_or_five_expected_players_make_an_unsure_result(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 6):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    row = _search(ctx, clock, pa)
    assert (row["status"], row["confidence"], row["expected_found"]) == ("checked", "unsure", 5)


def test_six_expected_players_make_a_sure_result(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    row = _search(ctx, clock, pa)
    assert (row["confidence"], row["expected_found"], row["report_code"]) == ("sure", 6, "R")             # the code of the scored pulls (the fake scorer calls it R)
    found = ctx.db.party_fflogs_members(pa)
    assert found == {str(i): i <= 6 for i in range(1, 9)}


def test_a_member_found_through_an_alt_counts_once(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_char(ctx, uid=1, name="Alt One", fflogs_id=2001)
    for i in range(1, 6):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls.players = ["Char 1", "Alt One", "Char 2", "Char 3", "Char 4", "Char 5"]
    found, by_member = prog_queue.expected_found(ctx, pa, {(n.lower(), "exodus") for n in pulls.players})
    assert found == 5 and by_member["1"] is True


def test_a_party_smaller_than_the_minimum_never_gets_a_result(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for did in range(4, 9):                                                 # three players left in the party
        ctx.db.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = ?", (pa, str(did)))
    ctx.db.conn.commit()
    for i in range(1, 4):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    assert _search(ctx, clock, pa) is None


def add_pf(ctx, pid, name, role="melee"):
    ctx.db.conn.execute("INSERT INTO party_pf (party_id, role, name, added_utc, added_by) VALUES (?, ?, NULL, 'x', '1')",
                        (pid, role))
    ctx.db.conn.commit()
    pf = ctx.db.party_pf(pid)[-1]
    ctx.db.set_pf_character(pf["id"], name, "Exodus", "77", 1, NOW)
    return pf["id"]


def test_a_pf_character_is_tried_after_members_and_alts(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_pf(ctx, pa, "Pf Pal")
    for i in range(1, 6):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls["Pf Pal"] = [(_inside(ctx, pa), UP_TO(5))]
    ctx.fflogs.unknown = {f"Char {i}" for i in range(1, 9)}             # only the PF player uploaded
    row = _search(ctx, clock, pa)
    assert ctx.fflogs.asked[-1] == "Pf Pal"
    assert (row["status"], row["reached_idx"], row["confidence"], row["expected_found"]) == ("checked", 5, "sure", 6)
    assert ctx.db.party_pf(pa)[0]["in_log"] == 1
    assert progscore.get_scores(ctx.db, char_named(ctx, "Char 1")["id"], 1074)["confirmed_idx"] == 5


def test_a_sure_notice_says_how_many_expected_players_were_found(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    text = notices.sent[0]["content"]
    assert "(6 of 8 expected players in the log)" in text and "Is that right?" in text


def test_an_unsure_notice_asks_for_the_right_log(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_pf(ctx, pa, "Pf Pal")
    for i in range(1, 6):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    post = notices.sent[0]
    assert ("but only 5 of 9 expected players are in the log, so I'm not sure it's this party's. "
            "Add the right log link if you have one.") in post["content"]
    assert f"fflink:{pa}" in notice_buttons(post)


def test_a_test_partys_result_goes_to_the_parties_channel_and_a_copy_to_organizers(ctx, make_run, clock, pulls,
                                                                                   notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    tester_chan = Notices()
    ctx.cfg["parties_channel_id"] = 555
    chans = {77: notices, 555: tester_chan, 999: Notices()}

    async def get_channel(cid):
        return chans.get(int(cid))
    ctx.get_channel = get_channel
    ctx.db.add_fflogs_test(pa, 100, 999, 3, "alt", NOW)                   # typed in 999: not where it goes
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    mine = tester_chan.sent[0]
    assert mine["content"].startswith("<@3> 🧪 Your FFLogs test")
    assert "I'm playing a different character than the one I picked" in mine["content"]
    assert [u.id for u in mine["allowed_mentions"].users] == [3]
    assert notices.sent[0]["content"].startswith("🧪 Test by <@3>:")
    assert notices.sent[0]["allowed_mentions"].users is False


def test_a_test_party_is_searched_only_once(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.db.add_fflogs_test(pa, 100, 999, 3, "no_upload", NOW)
    row = _search(ctx, clock, pa)
    assert row["status"] == "no_logs"                                      # no 2 h / 12 h retries
    assert ctx.db.queued_prog_jobs_of_party(pa) == []


def test_a_test_already_waiting_for_a_retry_still_gets_that_search(ctx, make_run, clock, pulls, notices):
    """Queued under the old 2 h / 12 h waits: the search it waits for runs (and can find the log) before it ends."""
    run, pa, _ = setup_party(ctx, make_run, clock)
    _search(ctx, clock, pa)
    later(ctx, clock, 121)
    run_async(prog_queue.run_jobs(ctx))
    ctx.db.add_fflogs_test(pa, 100, 999, 3, None, NOW)
    [job] = ctx.db.queued_prog_jobs_of_party(pa)
    assert job["attempts"] == 2
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    later(ctx, clock, 721)
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa)["status"] == "checked"


def test_the_tester_can_check_their_own_test(ctx, make_run, clock, pulls):
    from bot import fflogs_views
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.db.add_fflogs_test(pa, 100, 555, 3, None, NOW)
    tester = type("U", (), {"id": 3, "roles": [], "guild_permissions": None})()
    stranger = type("U", (), {"id": 4, "roles": [], "guild_permissions": None})()
    assert fflogs_views.may_check(ctx, tester, pa) and not fflogs_views.may_check(ctx, stranger, pa)



# ---------------------------------------------------------------- review fixes

def _save_pulls(ctx, name, code, at, reached):
    """Pulls of another report stored for a character (as a prog map scan or /prog lookup would)."""
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(1))
    char = char_named(ctx, name)
    state = progscore.load_state(ctx.db, char["id"], doc["encounter_id"]) or make_state(doc, [[0]])
    state["pulls"] = {k: p for k, p in state["pulls"].items() if not k.startswith(code)}
    state["pulls"][f"{code}#0"] = {**make_state(doc, [reached])["pulls"]["R#0"], "at": at}
    prog_scorer.refresh_highest(state)
    progscore.save_state(ctx.db, char["id"], doc["encounter_id"], state, NOW)


def test_pulls_of_a_report_the_search_never_accepted_make_no_result(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    for i in (1, 2):                                                   # two members played with another group
        _save_pulls(ctx, f"Char {i}", "OTHER", _inside(ctx, pa), UP_TO(9))
    row = prog_queue.finalize_party(ctx, pa)
    assert row["status"] == "no_logs" and row["reached_idx"] is None


def test_only_the_accepted_report_counts_towards_how_sure(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 5):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    assert _search(ctx, clock, pa)["confidence"] == "unsure"
    for i in (5, 6):                                                   # pulls of another report, saved later
        _save_pulls(ctx, f"Char {i}", "OTHER", _inside(ctx, pa), UP_TO(9))
    row = prog_queue.finalize_party(ctx, pa)
    assert (row["confidence"], row["expected_found"], row["reached_idx"]) == ("unsure", 4, 5)


def test_a_renamed_pf_seat_no_longer_counts_as_in_the_log(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    seat = add_pf(ctx, pa, "Pf Pal")
    for i in range(1, 6):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls.players = [f"Char {i}" for i in range(1, 6)] + ["Pf Pal"]
    assert _search(ctx, clock, pa)["expected_found"] == 6
    ctx.db.set_pf_character(seat, "Other Pal", "Exodus", "78", 1, NOW)
    assert ctx.db.party_pf(pa)[0]["in_log"] is None
    assert prog_queue.finalize_party(ctx, pa)["expected_found"] == 5


def test_a_pf_seat_naming_a_members_character_is_not_counted_twice(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_pf(ctx, pa, "Char 2")
    found, _ = prog_queue.expected_found(ctx, pa, {("char 1", "exodus"), ("char 2", "exodus")})
    assert found == 2


def test_each_report_is_read_once_per_search(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls.players = ["Char 1", "Char 2"]                               # every candidate turns up the same report
    _search(ctx, clock, pa)
    assert pulls.reads == ["R"]


def test_report_players_match_worlds_like_the_scorer(ctx, make_run, clock, monkeypatch):
    run, pa, _ = setup_party(ctx, make_run, clock)
    start = parse_iso(ctx.db.party(pa)["start_utc"])

    class Meta:
        async def query(self, q, v):
            return {"reportData": {"report": {
                "startTime": ms(start), "fights": [{"encounterID": 1074, "startTime": 60000, "friendlyPlayers": [1, 2]}],
                "masterData": {"actors": [{"id": 1, "name": "Char 1", "type": "Player", "server": None},
                                          {"id": 2, "name": "Char 2", "type": "Player", "server": "Exodus "}]}}}}
    ctx.fflogs = Meta()
    players, _ = run_async(prog_queue.report_players(ctx, "X", {1074}, start, start + timedelta(hours=2)))
    found, by = prog_queue.expected_found(ctx, pa, players)
    assert found == 2 and by["1"] and by["2"]


# ---------------------------------------------------------------- a log with too few known players is asked about

def _three_in_the_log(ctx, make_run, clock, pulls, test=True):
    """Party A's log has three of its players and a stranger; member 8 has no linked character."""
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.db.conn.execute("DELETE FROM characters WHERE discord_id = '8'")
    ctx.db.conn.commit()
    if test:
        ctx.db.add_fflogs_test(pa, 100, 999, 3, "normal", NOW)
    ctx.cfg["parties_channel_id"] = 555
    for i in range(1, 4):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    pulls.players = ["Char 1", "Char 2", "Char 3", "Tah'kho Stranger", "Limit Break"]
    return pa


def _press(ctx, button, pa, uid=3):
    from types import SimpleNamespace

    from conftest import player
    it = player(uid)
    it.client = SimpleNamespace(ctx=ctx)
    run_async(button(pa).callback(it))
    return it


def test_a_log_with_too_few_known_players_is_asked_about(ctx, make_run, clock, pulls, notices):
    pa = _three_in_the_log(ctx, make_run, clock, pulls)
    assert _search(ctx, clock, pa)["status"] == "no_logs"
    run_async(prog_queue.run_jobs(ctx))
    post = notices.sent[0]
    text = post["content"]
    assert ("I found a log that might be yours, but I only recognize 3 of your party in it, and I need 4 to be "
            "sure.") in text
    assert "https://www.fflogs.com/reports/R" in text and "found no logs" not in text
    assert "✅ Char 1 @ Exodus" in text and "➖ Char 4 @ Exodus: not in it" in text
    assert "❔ <@8>: no linked character, so I can't look for them" in text
    assert "**Also in the log:** Tah'kho Stranger\n" in text                # Limit Break isn't a player
    assert notice_buttons(post) == [f"ffyes:{pa}", f"ffno:{pa}", f"fflink:{pa}"]
    assert progscore.get_scores(ctx.db, char_named(ctx, "Char 1")["id"], 1074) is None        # nothing read yet


def test_yes_reads_the_log_as_the_partys(ctx, make_run, clock, pulls, notices):
    from bot.fflogs_views import FFLogsNoButton, FFLogsYesButton
    pa = _three_in_the_log(ctx, make_run, clock, pulls)
    pf = add_pf(ctx, pa, "Pf Pal")
    pulls.players = ["Char 1", "Char 2", "Pf Pal"]
    del pulls["Char 3"]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))                                     # the question is posted
    stranger = _press(ctx, FFLogsYesButton, pa, uid=5)
    assert "Only organizers" in stranger.response.sent[0]["content"]
    it = _press(ctx, FFLogsYesButton, pa)
    assert "✅ <@3> says this is the party's log. I'm reading it now" in it.response.edits[0]["content"]
    assert [c.item.custom_id for c in it.response.edits[0]["view"].children] == [f"fflink:{pa}"]
    again = _press(ctx, FFLogsNoButton, pa)                                 # on the other copy of the message
    assert "✅ <@3> says" in again.response.edits[0]["content"]
    notices.sent.clear()
    run_async(prog_queue.run_jobs(ctx))
    run_async(prog_queue.run_jobs(ctx))
    row = ctx.db.party_fflogs(pa)
    assert (row["status"], row["reached_idx"], row["expected_found"]) == ("checked", 5, 3)
    assert ctx.db.party_pf(pa)[0]["id"] == pf and ctx.db.party_pf(pa)[0]["in_log"] == 1
    text = notices.sent[0]["content"]
    assert "(3 of 9 expected players in the log)" in text and "I'm not sure" not in text


def test_no_drops_the_log(ctx, make_run, clock, pulls, notices):
    from bot.fflogs_views import FFLogsNoButton
    pa = _three_in_the_log(ctx, make_run, clock, pulls)
    _search(ctx, clock, pa)
    it = _press(ctx, FFLogsNoButton, pa)
    assert "❌ <@3> says the log I found isn't this party's." in it.response.edits[0]["content"]
    assert ctx.db.queued_prog_jobs_of_party(pa) == [] and ctx.db.party_fflogs_reports(pa) == set()
    prog_queue.enqueue_party_end(ctx, pa)                                   # searched again: not offered twice
    later(ctx, clock, 16)
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs_maybe(pa)["answer"] == "no"


def test_one_known_player_is_not_worth_asking(ctx, make_run, clock, pulls, notices):
    pa = _three_in_the_log(ctx, make_run, clock, pulls)
    pulls.players = ["Char 1", "Some One"]
    _search(ctx, clock, pa)
    assert ctx.db.party_fflogs_maybe(pa) is None
    run_async(prog_queue.run_jobs(ctx))
    assert "found no logs" in notices.sent[0]["content"]


def test_an_event_partys_log_is_asked_about_after_the_retries(ctx, make_run, clock, pulls, notices):
    pa = _three_in_the_log(ctx, make_run, clock, pulls, test=False)
    assert _search(ctx, clock, pa) is None and ctx.db.party_fflogs_maybe(pa) is None
    for minutes in (121, 721):
        due(ctx, clock, minutes)
    run_async(prog_queue.run_jobs(ctx))
    text = notices.sent[0]["content"]
    assert "I found a log that might be this party's, but I only recognize 3 of its players in it" in text
    assert "📜 FFLogs for **" in text and "party 1" in text


def test_reopening_a_party_forgets_the_log_asked_about(ctx, make_run, clock, pulls):
    pa = _three_in_the_log(ctx, make_run, clock, pulls, test=False)
    ctx.db.set_party_fflogs_maybe(pa, "R", [["Char 1", "Exodus"]])
    end(ctx, pa)
    assert ctx.db.undo_end_party(pa, NOW, 1)
    assert ctx.db.party_fflogs_maybe(pa) is None


def test_a_link_given_by_hand_counts_pf_players_and_alts(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_pf(ctx, pa, "Pf Pal")
    alt = add_alt(ctx, 2, "Alt Two", 3002)
    players = {("char 1", ""): "Char 1", ("alt two", ""): "Alt Two", ("pf pal", ""): "Pf Pal"}
    present = prog_queue.mark_present(ctx, pa, players)
    assert sorted(c["name"] for c in present) == ["Alt Two", "Char 1"]
    assert ctx.db.party_pf(pa)[0]["in_log"] == 1


def test_queueing_a_search_is_logged(ctx, make_run, clock, pulls, caplog):
    run, pa, _ = setup_party(ctx, make_run, clock)
    end(ctx, pa)
    with caplog.at_level(logging.INFO, logger="raidbot"):
        prog_queue.enqueue_party_end(ctx, pa)
    assert any(f"party {pa} " in s and "queued, due " in s and s.endswith(" UTC") for s in search_log(caplog))


def test_the_result_names_the_phase_of_the_point(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(1))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    assert "reached **1: P1 Cleanse** (6 of 8" in notices.sent[0]["content"]        # as in the signup menus


# ---------------------------------------------------------------- whichever linked character is in the log

def test_a_member_on_another_linked_character_is_read_and_counted(ctx, make_run, clock, pulls, notices):
    """The party's log has members 3 and 4 on alts they did not pick: both are read, counted and get the prog."""
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_char(ctx, uid=3, name="Alt Three", fflogs_id=3003)
    add_char(ctx, uid=4, name="Alt Four", fflogs_id=3004)
    names = ["Char 1", "Char 2", "Alt Three", "Alt Four", "Char 5", "Char 6"]
    for name in names:
        pulls[name] = [(_inside(ctx, pa), UP_TO(5))]
    row = _search(ctx, clock, pa)
    assert (row["expected_found"], row["members_checked"], row["confidence"]) == (6, 6, "sure")
    for name in ("Alt Three", "Alt Four"):
        assert progscore.get_scores(ctx.db, char_named(ctx, name)["id"], 1074)["confirmed_idx"] == 5


def test_a_result_resting_on_alts_still_links_its_log(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_char(ctx, uid=1, name="Alt One", fflogs_id=3001)
    end(ctx, pa)
    ctx.db.add_party_fflogs_reports(pa, ["R"])
    _save_pulls(ctx, "Alt One", "R", _inside(ctx, pa), UP_TO(5))
    assert prog_queue._report_codes(ctx, pa) == ["R"]


def test_a_member_who_played_two_characters_has_both_read(ctx, make_run, clock, pulls):
    run, pa, _ = setup_party(ctx, make_run, clock)
    add_char(ctx, uid=2, name="Alt Two", fflogs_id=3002)
    present = prog_queue.mark_present(ctx, pa, {("char 2", ""): "Char 2", ("alt two", ""): "Alt Two"})
    assert [c["name"] for c in present] == ["Char 2", "Alt Two"]


# ---------------------------------------------------------------- a log that is still being uploaded

def test_a_search_waits_for_a_pull_that_is_still_going(ctx, make_run, clock, pulls, caplog):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    end(ctx, pa)
    prog_queue.enqueue_party_end(ctx, pa)
    later(ctx, clock, 16)
    pulls.running = [ms(ctx.now() - timedelta(minutes=5))]
    with caplog.at_level(logging.INFO, logger="raidbot"):
        run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa) is None                               # no result from half a pull
    job = next(j for j in ctx.db.queued_prog_jobs_of_party(pa))
    assert job["attempts"] == 0                                          # not one of the "nothing uploaded" tries
    assert any("still going" in s for s in search_log(caplog))
    pulls.running = []
    later(ctx, clock, 10)
    run_async(prog_queue.run_jobs(ctx))
    assert ctx.db.party_fflogs(pa)["reached_idx"] == 5


def test_report_players_tells_which_pulls_are_still_going(ctx, make_run, clock):
    """Only this fight's; one from over 30 minutes ago had its upload cut off and must not hold the result."""
    run, pa, _ = setup_party(ctx, make_run, clock)
    start = parse_iso(ctx.db.party(pa)["start_utc"])
    ctx.now = lambda: start + timedelta(minutes=50)

    class Meta:
        async def query(self, q, v):
            return {"reportData": {"report": {
                "startTime": ms(start), "masterData": {"actors": []},
                "fights": [{"encounterID": 1074, "startTime": 1000, "inProgress": True},
                           {"encounterID": 1074, "startTime": 2_400_000, "inProgress": False},
                           {"encounterID": 1074, "startTime": 2_700_000, "inProgress": True},
                           {"encounterID": 9, "startTime": 2_700_000, "inProgress": True}]}}}
    ctx.fflogs = Meta()
    _, going = run_async(prog_queue.report_players(ctx, "X", {1074}, start, start + timedelta(hours=2)))
    assert going == [ms(start) + 2_700_000]


# ---------------------------------------------------------------- the same pull uploaded twice

def test_a_pull_in_two_logs_is_one_cleanup_pass(ctx, make_run, clock, pulls):
    from bot import cleanup_passes
    run, pa, _ = setup_party(ctx, make_run, clock)
    char, t = char_named(ctx, "Char 1"), int(_inside(ctx, pa))
    doc = progscore.load_doc(ctx.cfg, ctx.db.fight(1))
    pull = {"highest": 10, "kill": False}
    state = {"pulls": {"A#1": {**pull, "at": t}, "B#4": {**pull, "at": t + 2000},      # two uploads of one pull
                       "A#2": {**pull, "at": t + 900_000}}}
    ctx.db.upsert_progress(char["lodestone_id"], 1, {"checkpoint_idx": 10}, NOW)
    ctx.db.save_cleanup_passes(char["lodestone_id"], 1, cleanup_passes.with_times(cleanup_passes.from_state(doc, state),
                                                                                  state), "h", full=True)
    assert ctx.db.cleanup_passes([char["lodestone_id"]], 1, "h")[char["lodestone_id"]][5] == 2


# ---------------------------------------------------------------- who was not in the log

def test_the_result_names_who_was_not_found_and_why(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    ctx.db.conn.execute("DELETE FROM characters WHERE discord_id = '8'")
    ctx.db.conn.commit()
    add_pf(ctx, pa, "Pf Pal")
    for i in range(1, 7):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    line = next(x for x in notices.sent[0]["content"].splitlines() if x.startswith("Not found: "))
    assert sorted(line.removeprefix("Not found: ").split(", ")) == [
        "<@7> (none of their linked characters are in the log)", "<@8> (no linked character)",
        "Pf Pal @ Exodus (PF player)"]
    assert notices.sent[0]["allowed_mentions"].users is False                 # named, not pinged


def test_a_result_with_everyone_in_the_log_names_nobody(ctx, make_run, clock, pulls, notices):
    run, pa, _ = setup_party(ctx, make_run, clock)
    for i in range(1, 9):
        pulls[f"Char {i}"] = [(_inside(ctx, pa), UP_TO(5))]
    _search(ctx, clock, pa)
    run_async(prog_queue.run_jobs(ctx))
    assert "(8 of 8 expected players" in notices.sent[0]["content"] and "Not found" not in notices.sent[0]["content"]
