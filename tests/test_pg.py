"""bot/pg.py: the placeholder translation, rows, and the transaction behaviour the rest of the bot relies on."""
import pytest

from bot.pg import Conn, translate


def test_question_marks_become_placeholders_outside_quotes_only():
    assert translate("SELECT * FROM t WHERE a = ? AND b = ?") == "SELECT * FROM t WHERE a = %s AND b = %s"
    assert translate("SELECT '?' || ?") == "SELECT '?' || %s"
    assert translate("SELECT 'it''s ?', ?") == "SELECT 'it''s ?', %s"
    assert translate("SELECT \"odd?name\" FROM t WHERE x = ?") == "SELECT \"odd?name\" FROM t WHERE x = %s"


def test_a_literal_percent_is_kept_literal():
    assert translate("SELECT 100 % ?") == "SELECT 100 %% %s"
    assert translate("SELECT 'a%' LIKE ?") == "SELECT 'a%%' LIKE %s"


def test_rows_read_by_name_position_and_dict(db_url):
    conn = Conn(db_url)
    row = conn.execute("SELECT 5 AS a, 'x' AS b").fetchone()
    assert (row["a"], row["b"], row[0], row[1]) == (5, "x", 5, "x")
    assert dict(row) == {"a": 5, "b": "x"} and tuple(row) == (5, "x") and len(row) == 2
    assert row == (5, "x") and list(row.keys()) == ["a", "b"]
    with pytest.raises(KeyError):
        row["nope"]
    conn.close()


def test_a_with_block_commits_on_success_and_rolls_back_on_error(db_url):
    conn, other = Conn(db_url), Conn(db_url)
    with conn:
        conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('1', 'A')")
    assert other.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 1
    with pytest.raises(RuntimeError):
        with conn:
            conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('2', 'B')")
            assert other.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 1     # not visible before commit
            raise RuntimeError("boom")
    assert other.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 1             # rolled back
    conn.close(), other.close()


def test_blocks_nest_and_an_inner_failure_can_be_caught_without_losing_the_outer_work(db_url):
    conn = Conn(db_url)
    with conn:
        conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('1', 'A')")
        with pytest.raises(Exception):
            with conn:
                conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('1', 'duplicate')")
        conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('2', 'B')")
    assert [r[0] for r in conn.execute("SELECT discord_id FROM players ORDER BY 1")] == ["1", "2"]
    conn.close()


def test_a_statement_outside_a_block_commits_by_itself(db_url):
    conn, other = Conn(db_url), Conn(db_url)
    conn.execute("INSERT INTO players (discord_id, display_name) VALUES ('1', 'A')")
    assert other.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 1
    assert not conn.in_transaction
    conn.close(), other.close()


def test_a_query_stuck_behind_a_lock_gives_up_instead_of_freezing_the_bot(db_url):
    """DB calls run on the event loop: one waiting on a migration's table lock must fail, not hang every command."""
    import time
    import psycopg
    conn, other = Conn(db_url), Conn(db_url)
    conn.execute("CREATE TABLE IF NOT EXISTS lock_probe (x INTEGER)")
    assert conn.execute("SHOW statement_timeout").fetchone()[0] == "30s"
    with other:
        other.execute("LOCK TABLE lock_probe IN ACCESS EXCLUSIVE MODE")          # like an ALTER TABLE in progress
        began = time.monotonic()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            conn.execute("SELECT * FROM lock_probe")
        assert time.monotonic() - began < 10


def test_the_first_transaction_after_the_database_dropped_the_connection_reconnects(db_url):
    conn, admin = Conn(db_url), Conn(db_url)
    conn.execute("CREATE TABLE IF NOT EXISTS reconnect_probe (x INTEGER)")
    pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
    admin.execute("SELECT pg_terminate_backend(?)", (pid,))                     # like a database restart
    with conn:
        conn.execute("INSERT INTO reconnect_probe VALUES (1)")
    assert admin.execute("SELECT count(*) FROM reconnect_probe").fetchone()[0] == 1


def test_credentials_can_come_from_the_environment_instead_of_the_url(db_url, monkeypatch):
    """docker-compose passes PGUSER / PGPASSWORD, so a password with @ / : # % can't break the URL."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    parts = conninfo_to_dict(db_url)
    monkeypatch.setenv("PGUSER", parts.pop("user"))
    monkeypatch.setenv("PGPASSWORD", parts.pop("password", "") or "")
    conn = Conn(make_conninfo(**parts))
    assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_compose_keeps_the_password_out_of_the_database_url():
    from pathlib import Path
    compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text()
    urls = [line for line in compose.splitlines() if "DATABASE_URL:" in line]
    assert urls and not any("POSTGRES_PASSWORD" in line for line in urls)
