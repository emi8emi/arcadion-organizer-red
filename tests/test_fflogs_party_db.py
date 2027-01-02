"""Schema 35 and 36: who the log showed, how sure, PF characters and FFLogs test parties."""
from datetime import timedelta
from pathlib import Path

from bot import db as dbmod
from conftest import NOW


def _party(ctx, make_run):
    run = make_run()
    slot = ctx.db.conn.execute("SELECT id FROM slots WHERE run_id = ? ORDER BY id LIMIT 1", (run["id"],)).fetchone()
    return run, ctx.db.create_manual_party(slot["id"], 1, NOW, None)


def test_the_bot_asks_for_the_newest_migration():
    folder = Path(__file__).resolve().parent.parent / "dashboard/server/app/migrations"
    assert dbmod.REQUIRED_SCHEMA_VERSION == max(int(f.name[:4]) for f in folder.glob("0*.sql"))


def test_a_result_without_confidence_keeps_it_empty(ctx, make_run):
    _, pid = _party(ctx, make_run)
    ctx.db.set_party_fflogs(pid, "checked", 3, 6, 8, NOW)
    row = ctx.db.party_fflogs(pid)
    assert (row["confidence"], row["expected_found"], row["report_code"]) == (None, None, None)
    ctx.db.set_party_fflogs(pid, "checked", 3, 6, 8, NOW, confidence="unsure", expected_found=5, report_code="AbC")
    row = ctx.db.party_fflogs(pid)
    assert (row["confidence"], row["expected_found"], row["report_code"]) == ("unsure", 5, "AbC")


def test_members_found_in_the_log_round_trip(ctx, make_run):
    _, pid = _party(ctx, make_run)
    assert ctx.db.party_fflogs_members(pid) == {}
    ctx.db.set_party_fflogs_members(pid, {1: True, "2": False})
    assert ctx.db.party_fflogs_members(pid) == {"1": True, "2": False}
    ctx.db.set_party_fflogs_members(pid, {"1": False})                     # a new result replaces the old one
    assert ctx.db.party_fflogs_members(pid) == {"1": False}


def test_a_pf_seat_holds_a_character(ctx, make_run):
    _, pid = _party(ctx, make_run)
    ctx.db.conn.execute("INSERT INTO party_pf (party_id, role, name, added_utc, added_by) VALUES (?, 'melee', 'Bob', 'x', '1')",
                        (pid,))
    ctx.db.conn.commit()
    pf = ctx.db.party_pf(pid)[0]
    ctx.db.set_pf_character(pf["id"], "Pf Friend", "Exodus", "123", 5, NOW)
    pf = ctx.db.party_pf(pid)[0]
    assert (pf["char_name"], pf["char_world"], pf["lodestone_id"], pf["char_by"]) == ("Pf Friend", "Exodus", "123", "5")
    assert pf["name"] == "Bob"


def test_one_test_run_per_server(ctx):
    assert ctx.db.test_run(100, 1) is None
    rid = ctx.db.create_test_run(100, 1, NOW)
    assert ctx.db.create_test_run(100, 1, NOW) == rid
    run = ctx.db.test_run(100, 1)
    assert run["id"] == rid and run["is_test"] == 1 and run["status"] == "closed"
    assert ctx.db.create_test_run(200, 1, NOW) != rid
    assert run["name"].startswith("🧪 FFLogs tests (")


def test_a_test_slot_and_its_test_row(ctx):
    rid = ctx.db.create_test_run(100, 1, NOW)
    s1 = ctx.db.add_test_slot(rid, NOW, 240)
    s2 = ctx.db.add_test_slot(rid, NOW, 240)                               # two testers starting the same minute
    assert s1 != s2 and ctx.db.slot(s1)["minutes"] == 240
    pid = ctx.db.create_manual_party(s1, 7, NOW, None)
    ctx.db.add_fflogs_test(pid, 100, 555, 7, "alt", NOW)
    assert ctx.db.open_fflogs_test(7)["party_id"] == pid
    assert ctx.db.fflogs_test(pid)["channel_id"] == "555"
    assert [r["party_id"] for r in ctx.db.fflogs_tests_to_end(NOW + timedelta(hours=1))] == [pid]
    ctx.db.end_fflogs_test(pid, NOW)
    assert ctx.db.open_fflogs_test(7) is None
    assert ctx.db.fflogs_tests_to_end(NOW + timedelta(hours=1)) == []
