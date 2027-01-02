"""Database access. Plain synchronous psycopg: fine for a 20-60 person community bot.

Every method that changes data commits before returning. Times are UTC ISO strings.

The database is PostgreSQL, reached through bot/pg.py (queries are written with `?` placeholders there).
The bot does not own the schema: the dashboard does (dashboard/server/app/migrations/). Opening a `DB`
only checks that the database has been migrated far enough, and refuses to start otherwise.
"""
import json
from collections import namedtuple
from datetime import timedelta, datetime, timezone
from pathlib import Path

import psycopg.errors

from .config import ROLES
from .pg import Conn

PROG_POINTS_DIR = Path(__file__).resolve().parent.parent / "prog_points"

# The newest dashboard migration this code depends on. Raise it in the same change that starts using a
# new table or column; a database that is further along is fine (migrations only add things).
REQUIRED_SCHEMA_VERSION = 43


GUILD_SETTING_KEYS = ("organizer_role_id", "reminder_channel_id", "parties_channel_id",
                      "user_panel_channel_id", "user_panel_message_id", "timezone")


SolverSettings = namedtuple("SolverSettings", "mode wait_minutes")          # /solver


class SchemaNotReady(RuntimeError):
    """The database has not been migrated to the version this bot needs."""


def check_schema(conn, where="the database"):
    have = 0
    if conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is not None:
        have = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    if have < REQUIRED_SCHEMA_VERSION:
        raise SchemaNotReady(
            f"{where} is at schema version {have} but this bot needs {REQUIRED_SCHEMA_VERSION}. The dashboard owns "
            f"the schema: start the dashboard (it migrates on startup), or run `python -m app.migrate` in "
            f"dashboard/server, then start the bot again.")


class DuplicateRun(Exception):
    """A run with that name already exists in the server."""


class DraftConflict(Exception):
    """The run already has confirmed parties, so a draft must not overwrite them."""


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text):
    return datetime.fromisoformat(text)


def join_roles(roles):
    """Store roles in a fixed order so equal sets always look the same."""
    return ",".join(r for r in ROLES if r in set(roles))


def split_roles(text):
    return [r for r in (text or "").split(",") if r]


def _member_dict(m):
    return {"discord_id": m["discord_id"], "role": m["role"], "is_helper": int(m["is_helper"]),
            "placed_down": int(m["placed_down"]), "distance": int(m["distance"])}


class DB:
    def __init__(self, url, prog_dir=None):
        self.conn = Conn(url)
        try:
            check_schema(self.conn, "the database")
        except Exception:
            self.conn.close()
            raise
        from .progscore import sync_fights               # fights + checkpoints come from the prog point files
        sync_fights(self, prog_dir or PROG_POINTS_DIR)

    def close(self):
        self.conn.close()

    # ------------------------------------------------------------ fights

    def fights(self):
        return self.conn.execute("SELECT * FROM fights ORDER BY id").fetchall()

    def find_fight(self, text):
        """Exact name or short name first, then a unique 'contains' match. None if unclear."""
        t = text.strip().lower()
        rows = self.fights()
        for r in rows:
            if t in (r["name"].lower(), (r["short_name"] or "").lower()):
                return r
        hits = [r for r in rows if t and t in r["name"].lower()]
        return hits[0] if len(hits) == 1 else None

    def fight(self, fight_id):
        return self.conn.execute("SELECT * FROM fights WHERE id = ?", (fight_id,)).fetchone()

    def checkpoints(self, fight_id):
        return self.conn.execute(
            "SELECT idx, phase, name FROM checkpoints WHERE fight_id = ? ORDER BY idx", (fight_id,)
        ).fetchall()

    # ------------------------------------------------------------ runs

    def create_run(self, *, guild_id, name, fight_id, start_date, end_date, cutoffs, slots,
                   created_by, earliest=None, latest=None, now, spec=None, open_at=None, mode="roles",
                   party_size=None):
        """`cutoffs` maps each day ('2026-11-02') to the UTC datetime its signups close. `spec` is the event's
        JSON description (bot/events.py) and `open_at` when the bot should open it by itself."""
        legacy_deadline = max(cutoffs.values())            # only kept so old code and old databases still make sense
        try:
            with self.conn:
                run_id = self.conn.execute(
                    """INSERT INTO runs (guild_id, name, fight_id, start_date, end_date, earliest_start,
                                         latest_start, signup_deadline_utc, status, created_by, created_utc,
                                         spec, open_at_utc, mode, party_size)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?::jsonb, ?, ?, ?) RETURNING id""",
                    (str(guild_id), name, fight_id, str(start_date), str(end_date), earliest, latest,
                     iso(legacy_deadline), str(created_by), iso(now),
                     None if spec is None else json.dumps(spec), None if open_at is None else iso(open_at),
                     mode, party_size),
                    ).fetchone()["id"]
                self.conn.executemany(
                    "INSERT INTO slots (run_id, slot_key, start_utc, minutes) VALUES (?, ?, ?, ?)",
                    [(run_id, s.key, iso(s.start_utc), s.minutes) for s in slots])
                self.conn.executemany(
                    "INSERT INTO run_days (run_id, day, cutoff_utc, planned_cutoff_utc) VALUES (?, ?, ?, ?)",
                    [(run_id, day, iso(cutoff), iso(cutoff)) for day, cutoff in sorted(cutoffs.items())])
        except psycopg.errors.UniqueViolation as e:
            if e.diag.constraint_name == "runs_guild_name_key":
                raise DuplicateRun(name) from e
            raise
        return run_id

    def run(self, run_id):
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def get_run(self, guild_id, name=None):
        """A run by name (case-insensitive), or the newest run in the server when no name is given."""
        if name:
            return self.conn.execute(
                "SELECT * FROM runs WHERE guild_id = ? AND lower(name) = lower(?) AND is_test = 0",
                (str(guild_id), name.strip())).fetchone()
        return self.conn.execute(
            "SELECT * FROM runs WHERE guild_id = ? AND is_test = 0 ORDER BY id DESC LIMIT 1", (str(guild_id),)).fetchone()

    def open_run(self, guild_id):
        return self.conn.execute(
            "SELECT * FROM runs WHERE guild_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
            (str(guild_id),)).fetchone()

    def open_runs(self, guild_id):
        """Every run of the server that is open for signups (several events can run at the same time)."""
        return self.conn.execute(
            "SELECT * FROM runs WHERE guild_id = ? AND status = 'open' ORDER BY id", (str(guild_id),)).fetchall()

    def guild_runs(self, guild_id):
        """Every run of the server, oldest first."""
        return self.conn.execute("SELECT * FROM runs WHERE guild_id = ? AND is_test = 0 ORDER BY id",
                                 (str(guild_id),)).fetchall()

    def run_last_slot_end(self, run_id):
        """UTC end of the run's last slot (scheduled length), or None for a run without slots."""
        rows = self.conn.execute("SELECT start_utc, minutes FROM slots WHERE run_id = ?", (run_id,)).fetchall()
        return max((parse_iso(r["start_utc"]) + timedelta(minutes=r["minutes"]) for r in rows), default=None)

    def announced_runs(self, since=None):
        """Every run on every server whose announcement message we posted. With `since`, a closed run is left out
        when it has slots, none starts after `since` minus a day (slots are hours long) and it was not cancelled
        after that either: those cards no longer change (the caller makes the exact check)."""
        if since is None:
            return self.conn.execute("SELECT * FROM runs WHERE announce_message_id IS NOT NULL ORDER BY id").fetchall()
        edge = iso(since - timedelta(days=1))
        return self.conn.execute(
            """SELECT * FROM runs r WHERE r.announce_message_id IS NOT NULL
                 AND (r.status <> 'closed' OR r.cancelled_utc >= ?
                      OR NOT EXISTS (SELECT 1 FROM slots s WHERE s.run_id = r.id)
                      OR EXISTS (SELECT 1 FROM slots s WHERE s.run_id = r.id AND s.start_utc >= ?))
               ORDER BY r.id""", (edge, edge)).fetchall()

    def open_run_slot_ends(self):
        """{run_id: when its last slot ends (scheduled)} for every open run on every server that has slots."""
        rows = self.conn.execute(
            "SELECT s.run_id, s.start_utc, s.minutes FROM slots s JOIN runs r ON r.id = s.run_id "
            "WHERE r.status = 'open'").fetchall()
        ends = {}
        for r in rows:
            end = parse_iso(r["start_utc"]) + timedelta(minutes=r["minutes"])
            ends[r["run_id"]] = max(ends.get(r["run_id"], end), end)
        return ends

    def due_scheduled_opens(self, now):
        """Drafts whose open_at has passed."""
        return self.conn.execute(
            "SELECT * FROM runs WHERE status = 'draft' AND open_at_utc IS NOT NULL AND open_at_utc <= ? ORDER BY id",
            (iso(now),)).fetchall()

    def update_run_details(self, run_id, name, party_size):
        """Rename a run and set an availability run's group size; the stored spec follows. DuplicateRun when the
        name is taken by another run of the server."""
        try:
            with self.conn:
                self.conn.execute(
                    """UPDATE runs SET name = ?, party_size = ?,
                       spec = CASE WHEN spec IS NULL THEN NULL ELSE
                              jsonb_set(CASE WHEN ?::int IS NULL THEN spec ELSE
                                        jsonb_set(spec, '{party_size}', to_jsonb(?::int)) END,
                                        '{name}', to_jsonb(?::text)) END
                       WHERE id = ?""", (name, party_size, party_size, party_size, name, run_id))
        except psycopg.errors.UniqueViolation as e:
            raise DuplicateRun(name) from e

    def add_days(self, run_id, slots, cutoffs):
        """Add days to a run: their slots and one cutoff each (`cutoffs` maps 'YYYY-MM-DD' to a UTC datetime)."""
        with self.conn:
            self.conn.executemany(
                "INSERT INTO slots (run_id, slot_key, start_utc, minutes) VALUES (?, ?, ?, ?)",
                [(run_id, sl.key, iso(sl.start_utc), sl.minutes) for sl in slots])
            self.conn.executemany(
                "INSERT INTO run_days (run_id, day, cutoff_utc, planned_cutoff_utc) VALUES (?, ?, ?, ?)",
                [(run_id, day, iso(cutoff), iso(cutoff)) for day, cutoff in sorted(cutoffs.items())])
            self._refresh_span(run_id)

    def day_blockers(self, run_id, day):
        """Why a day cannot be removed: it was exported, or it has parties. Empty list when it can go."""
        why = []
        if self.conn.execute("SELECT 1 FROM run_days WHERE run_id = ? AND day = ? AND exported_utc IS NOT NULL",
                             (run_id, day)).fetchone():
            why.append("it was exported")
        if self.conn.execute("SELECT 1 FROM parties p JOIN slots s ON s.id = p.slot_id "
                             "WHERE p.run_id = ? AND substr(s.slot_key, 1, 10) = ? LIMIT 1", (run_id, day)).fetchone():
            why.append("it has parties")
        return why

    def remove_days(self, run_id, days):
        """Remove days with their slots, signups and snapshot. Returns how many signups (ticks) were dropped."""
        dropped = 0
        with self.conn:
            for day in days:
                dropped += self.conn.execute(
                    "SELECT count(*) AS n FROM availability a JOIN slots s ON s.id = a.slot_id "
                    "WHERE a.run_id = ? AND substr(s.slot_key, 1, 10) = ?", (run_id, day)).fetchone()["n"]
                self.conn.execute("DELETE FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?", (run_id, day))
                self.conn.execute("DELETE FROM day_snapshots WHERE run_id = ? AND day = ?", (run_id, day))
                self.conn.execute("DELETE FROM run_days WHERE run_id = ? AND day = ?", (run_id, day))
            self._refresh_span(run_id)
        return dropped

    def _refresh_span(self, run_id):
        self.conn.execute(
            "UPDATE runs SET start_date = (SELECT min(day) FROM run_days WHERE run_id = ?), "
            "end_date = (SELECT max(day) FROM run_days WHERE run_id = ?) WHERE id = ?", (run_id, run_id, run_id))

    def set_spec(self, run_id, spec):
        with self.conn:
            self.conn.execute("UPDATE runs SET spec = ?::jsonb WHERE id = ?", (json.dumps(spec), run_id))

    def delete_run(self, run_id):
        """Delete a run and everything that hangs off it (days, slots, signups, parties, ratings: all cascade)."""
        with self.conn:
            self.conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def run_counts(self, run_id):
        """(players who ticked something, parties) of a run, for the delete confirmation."""
        players = self.conn.execute("SELECT count(DISTINCT discord_id) AS n FROM availability WHERE run_id = ?",
                                    (run_id,)).fetchone()["n"]
        parties = self.conn.execute("SELECT count(*) AS n FROM parties WHERE run_id = ?", (run_id,)).fetchone()["n"]
        return players, parties

    def clear_open_at(self, run_id):
        with self.conn:
            self.conn.execute("UPDATE runs SET open_at_utc = NULL WHERE id = ?", (run_id,))

    def set_announce_message(self, run_id, message_id):
        with self.conn:
            self.conn.execute("UPDATE runs SET announce_message_id = ? WHERE id = ?",
                              (None if message_id is None else str(message_id), run_id))

    def set_run_status(self, run_id, status):
        with self.conn:
            self.conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))

    def run_slots(self, run_id):
        return self.conn.execute(
            "SELECT * FROM slots WHERE run_id = ? ORDER BY start_utc", (run_id,)).fetchall()

    def slots_on(self, run_id, day):
        return self.conn.execute(
            "SELECT * FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ? ORDER BY start_utc",
            (run_id, day)).fetchall()

    # ------------------------------------------------------------ days (per-day cutoffs)

    def run_days(self, run_id):
        return self.conn.execute("SELECT * FROM run_days WHERE run_id = ? ORDER BY day", (run_id,)).fetchall()

    def run_day(self, run_id, day):
        return self.conn.execute(
            "SELECT * FROM run_days WHERE run_id = ? AND day = ?", (run_id, day)).fetchone()

    def set_cutoff(self, run_id, day, cutoff_utc, *, reset_export=False, planned=False):
        """Move one day's cutoff. `reset_export` forgets the export and reminders (the day reopened). `planned` also
        makes it the day's planned cutoff (an organizer's new plan; closing early leaves the planned one alone)."""
        with self.conn:
            self.conn.execute("UPDATE run_days SET cutoff_utc = ? WHERE run_id = ? AND day = ?",
                              (iso(cutoff_utc), run_id, day))
            if planned:
                self.conn.execute("UPDATE run_days SET planned_cutoff_utc = ? WHERE run_id = ? AND day = ?",
                                  (iso(cutoff_utc), run_id, day))
            if reset_export:
                self.conn.execute("UPDATE run_days SET exported_utc = NULL, last_reminded_utc = NULL "
                                  "WHERE run_id = ? AND day = ?", (run_id, day))

    # ------------------------------------------------------------ cancelling, the card, the event log

    def set_day_cancelled(self, run_id, day, when):
        """Mark one day cancelled at `when` (None: not cancelled)."""
        with self.conn:
            self.conn.execute("UPDATE run_days SET cancelled_utc = ? WHERE run_id = ? AND day = ?",
                              (None if when is None else iso(when), run_id, day))

    def set_run_cancel(self, run_id, cancelled_utc, cancelled_by, undo_until):
        with self.conn:
            self.conn.execute("UPDATE runs SET cancelled_utc = ?, cancelled_by = ?, cancel_undo_until_utc = ?, "
                              "cancel_notice_utc = NULL WHERE id = ?",
                              (iso(cancelled_utc), str(cancelled_by), iso(undo_until), run_id))

    def clear_run_cancel(self, run_id):
        """Undo a cancel: the event's cancel fields and every day's cancelled mark."""
        with self.conn:
            self.conn.execute("UPDATE runs SET cancelled_utc = NULL, cancelled_by = NULL, "
                              "cancel_undo_until_utc = NULL, cancel_notice_utc = NULL WHERE id = ?", (run_id,))
            self.conn.execute("UPDATE run_days SET cancelled_utc = NULL WHERE run_id = ?", (run_id,))

    def cancel_notices_due(self, now):
        """Cancelled runs whose undo window is over and whose party notices were not handled yet."""
        return self.conn.execute(
            "SELECT * FROM runs WHERE cancelled_utc IS NOT NULL AND cancel_notice_utc IS NULL "
            "AND cancel_undo_until_utc <= ? ORDER BY id", (iso(now),)).fetchall()

    def set_cancel_notice(self, run_id, when):
        with self.conn:
            self.conn.execute("UPDATE runs SET cancel_notice_utc = ? WHERE id = ?", (iso(when), run_id))

    def set_card_hash(self, run_id, h):
        with self.conn:
            self.conn.execute("UPDATE runs SET card_hash = ? WHERE id = ?", (h, run_id))

    def set_live_grid(self, run_id, channel_id, message_id, h=None):
        """Where an availability event's live grid card is (None, None: there is none any more) and its hash."""
        with self.conn:
            self.conn.execute("UPDATE runs SET grid_channel_id = ?, grid_message_id = ?, grid_hash = ? WHERE id = ?",
                              (None if channel_id is None else str(channel_id),
                               None if message_id is None else str(message_id), h, run_id))

    def set_grid_hash(self, run_id, h):
        with self.conn:
            self.conn.execute("UPDATE runs SET grid_hash = ? WHERE id = ?", (h, run_id))

    def live_grid_runs(self):
        """Runs with a live grid card posted, in id order."""
        return self.conn.execute("SELECT * FROM runs WHERE grid_message_id IS NOT NULL ORDER BY id").fetchall()

    def mark_tz_asked(self, discord_id, now):
        with self.conn:
            self.conn.execute("UPDATE players SET tz_asked_utc = ? WHERE discord_id = ?", (iso(now), str(discord_id)))

    def log_run(self, run_id, actor_id, action, now, detail=None):
        """One line of an event's history. `actor_id` None = the bot did it."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO run_log (run_id, at_utc, actor_id, action, detail) VALUES (?, ?, ?, ?, ?::jsonb)",
                (run_id, iso(now), None if actor_id is None else str(actor_id), action,
                 None if detail is None else json.dumps(detail)))

    def run_log(self, run_id, limit=5):
        return self.conn.execute("SELECT * FROM run_log WHERE run_id = ? ORDER BY at_utc DESC, id DESC LIMIT ?",
                                 (run_id, limit)).fetchall()

    def mark_exported(self, run_id, day, now):
        """The day was exported; the event's name at its first export stays its name in that day's exports."""
        with self.conn:
            self.conn.execute("UPDATE run_days SET export_name = COALESCE(export_name, "
                              "(SELECT name FROM runs WHERE id = ?)) WHERE run_id = ? AND day = ?", (run_id, run_id, day))
            self.conn.execute("UPDATE run_days SET exported_utc = ? WHERE run_id = ? AND day = ?",
                              (iso(now), run_id, day))

    def set_export_role_helpers(self, run_id, day, ids):
        """The helper-role holders a day's export used (import reads them back instead of the live member list)."""
        with self.conn:
            self.conn.execute("UPDATE run_days SET export_role_helpers = ? WHERE run_id = ? AND day = ?",
                              (json.dumps(sorted(str(i) for i in ids)), run_id, day))

    def mark_reminded(self, run_id, day, now):
        with self.conn:
            self.conn.execute("UPDATE run_days SET last_reminded_utc = ? WHERE run_id = ? AND day = ?",
                              (iso(now), run_id, day))

    def first_slot_start(self, run_id, day):
        """UTC start of the day's first slot, or None."""
        row = self.conn.execute(
            "SELECT MIN(start_utc) AS t FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?",
            (run_id, day)).fetchone()
        return parse_iso(row["t"]) if row and row["t"] else None

    def shortage_candidates(self, now, until):
        """Days still open that close by `until` and that nobody looked at for missing players yet (shortage.py)."""
        return self.conn.execute(
            """SELECT d.*, r.guild_id, r.name AS run_name FROM run_days d JOIN runs r ON r.id = d.run_id
               WHERE r.status = 'open' AND r.mode = 'roles' AND d.exported_utc IS NULL AND d.cancelled_utc IS NULL
                 AND d.shortage_utc IS NULL AND d.cutoff_utc > ? AND d.cutoff_utc <= ?
               ORDER BY d.cutoff_utc, r.id, d.day""", (iso(now), iso(until))).fetchall()

    def mark_shortage(self, run_id, day, now):
        with self.conn:
            self.conn.execute("UPDATE run_days SET shortage_utc = ? WHERE run_id = ? AND day = ?", (iso(now), run_id, day))

    def reminder_candidates(self, now):
        """Days that might need an export: runs that were opened, cutoff passed, not exported yet."""
        return self.conn.execute(
            """SELECT d.*, r.guild_id, r.name AS run_name FROM run_days d JOIN runs r ON r.id = d.run_id
               WHERE r.status IN ('open', 'closed') AND r.mode = 'roles' AND d.exported_utc IS NULL
                 AND d.cancelled_utc IS NULL AND d.cutoff_utc <= ?
               ORDER BY d.cutoff_utc, r.id, d.day""", (iso(now),)).fetchall()

    def played_counts(self, run_id, before_day):
        """Parties each player has in this run on days strictly before `before_day`.

        Only approved parties count (confirmed or done); an unapproved draft is not counted.
        """
        rows = self.conn.execute(
            """SELECT m.discord_id, COUNT(*) AS n
               FROM party_members m JOIN parties p ON p.id = m.party_id JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? AND p.status IN ('confirmed', 'done') AND substr(s.slot_key, 1, 10) < ?
               GROUP BY m.discord_id""",
            (run_id, before_day)).fetchall()
        return {r["discord_id"]: r["n"] for r in rows}

    # ------------------------------------------------------------ players

    # players.prog_index (one number for every fight) is no longer read: prog is per fight, in player_prog.
    PLAYER_COLUMNS = "p.discord_id, p.display_name, p.roles, p.timezone, p.updated_utc, p.tz, p.tz_asked_utc"

    def get_player(self, discord_id, fight_id=None):
        """The players row, with `prog_index` this player picked for `fight_id` (None without a fight)."""
        return self.conn.execute(
            f"SELECT {self.PLAYER_COLUMNS}, pp.prog_index FROM players p "
            "LEFT JOIN player_prog pp ON pp.discord_id = p.discord_id AND pp.fight_id = ? "
            "WHERE p.discord_id = ?", (fight_id, str(discord_id))).fetchone()

    def upsert_player(self, discord_id, display_name, *, roles=None, prog_index=None, fight_id=None, tz=None,
                      now=None):
        """Create the player if new; update only the fields that are given. A prog is always for one fight."""
        if prog_index is not None and fight_id is None:
            raise ValueError("a prog is picked for a fight: pass fight_id")
        did = str(discord_id)
        stamp = iso(now) if now else None
        with self.conn:
            if self.get_player(did) is None:
                self.conn.execute("INSERT INTO players (discord_id, display_name) VALUES (?, ?)", (did, display_name))
            self.conn.execute("UPDATE players SET display_name = ?, updated_utc = COALESCE(?, updated_utc) "
                              "WHERE discord_id = ?", (display_name, stamp, did))
            if roles is not None:
                self.conn.execute("UPDATE players SET roles = ? WHERE discord_id = ?", (join_roles(roles), did))
            if prog_index is not None:
                self.conn.execute(
                    "INSERT INTO player_prog (discord_id, fight_id, prog_index, updated_utc) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (discord_id, fight_id) DO UPDATE SET prog_index = EXCLUDED.prog_index, "
                    "updated_utc = EXCLUDED.updated_utc", (did, fight_id, prog_index, stamp))
            if tz is not None:                         # players.tz (migration 0025); players.timezone is unused
                self.conn.execute("UPDATE players SET tz = ? WHERE discord_id = ?", (tz, did))
        return self.get_player(did, fight_id)

    def panel_guilds(self):
        """Ids of the servers with a posted player panel."""
        return [r["guild_id"] for r in self.conn.execute(
            "SELECT guild_id FROM guild_settings WHERE user_panel_message_id IS NOT NULL ORDER BY guild_id")]

    def set_player_tz(self, discord_id, tz):
        """The player's own timezone (players.tz), or None to follow the server's default again."""
        did = str(discord_id)
        with self.conn:
            self.conn.execute("INSERT INTO players (discord_id, display_name) VALUES (?, ?) ON CONFLICT DO NOTHING",
                              (did, did))
            self.conn.execute("UPDATE players SET tz = ? WHERE discord_id = ?", (tz, did))

    # ------------------------------------------------------------ availability

    def players_by_ids(self, discord_ids, fight_id=None):
        """{discord_id: players row} in one query (missing players are left out); prog as in get_player."""
        ids = sorted({str(d) for d in discord_ids})
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        return {r["discord_id"]: r for r in self.conn.execute(
            f"SELECT {self.PLAYER_COLUMNS}, pp.prog_index FROM players p "
            "LEFT JOIN player_prog pp ON pp.discord_id = p.discord_id AND pp.fight_id = ? "
            f"WHERE p.discord_id IN ({marks})", [fight_id, *ids]).fetchall()}

    def ticked_keys_many(self, run_id, discord_ids):
        """{discord_id: set of slot keys ticked in the run}, one query."""
        ids = sorted({str(d) for d in discord_ids})
        out = {d: set() for d in ids}
        if not ids:
            return out
        marks = ", ".join("?" for _ in ids)
        for r in self.conn.execute(
                f"SELECT a.discord_id, s.slot_key FROM availability a JOIN slots s ON s.id = a.slot_id "
                f"WHERE a.run_id = ? AND a.discord_id IN ({marks})", (run_id, *ids)).fetchall():
            out[r["discord_id"]].add(r["slot_key"])
        return out

    def player_parties_many(self, run_id, discord_ids, statuses=("confirmed", "done")):
        """{discord_id: player_parties rows}, one query."""
        ids = sorted({str(d) for d in discord_ids})
        out = {d: [] for d in ids}
        if not ids:
            return out
        marks, smarks = ", ".join("?" for _ in ids), ",".join("?" for _ in statuses)
        for r in self.conn.execute(
                f"""SELECT m.discord_id, s.slot_key, s.start_utc, s.minutes, p.party_index, p.status, m.role
                    FROM party_members m JOIN parties p ON p.id = m.party_id JOIN slots s ON s.id = p.slot_id
                    WHERE p.run_id = ? AND m.discord_id IN ({marks}) AND p.status IN ({smarks})
                    ORDER BY s.start_utc""", (run_id, *ids, *statuses)).fetchall():
            out[r["discord_id"]].append(r)
        return out

    def limits_many(self, run_id, discord_ids, cfg):
        """{discord_id: get_limits(...)}, one query."""
        ids = sorted({str(d) for d in discord_ids})
        rows = {}
        if ids:
            marks = ", ".join("?" for _ in ids)
            rows = {r["discord_id"]: r for r in self.conn.execute(
                f"SELECT * FROM limits WHERE run_id = ? AND discord_id IN ({marks})", (run_id, *ids)).fetchall()}
        out = {}
        for d in ids:
            row = rows.get(d)
            out[d] = ({"max_per_day": row["max_per_day"], "max_per_run": row["max_per_run"],
                       "drop_checkpoints": row["drop_checkpoints"], "is_default": False} if row else
                      {"max_per_day": cfg["default_max_per_day"], "max_per_run": cfg["default_max_per_run"],
                       "drop_checkpoints": 0, "is_default": True})
        return out

    def ticked_keys(self, run_id, discord_id):
        rows = self.conn.execute(
            """SELECT s.slot_key FROM availability a JOIN slots s ON s.id = a.slot_id
               WHERE a.run_id = ? AND a.discord_id = ? ORDER BY s.start_utc""",
            (run_id, str(discord_id))).fetchall()
        return [r["slot_key"] for r in rows]

    def double_bookings(self, run_id, discord_id, now=None):
        """Slots this player ticked in this run that overlap a slot they ticked in another run that is not cancelled
        (a closed one is waiting for its draft, so that seat may still come): [(start_utc, other run name)], earliest
        first. Events can run at the same time, so the same person may sign up for both; this only lets the bot warn
        them."""
        rows = self.conn.execute(
            """SELECT s.id, s.start_utc, s.minutes, s.run_id, r.name, r.status
               FROM availability a JOIN slots s ON s.id = a.slot_id JOIN runs r ON r.id = s.run_id
               LEFT JOIN run_days d ON d.run_id = s.run_id AND d.day = substr(s.slot_key, 1, 10)
               WHERE a.discord_id = ? AND r.cancelled_utc IS NULL AND d.cancelled_utc IS NULL
                 AND r.guild_id = (SELECT guild_id FROM runs WHERE id = ?)""",
            (str(discord_id), run_id)).fetchall()
        spans = [(parse_iso(r["start_utc"]), parse_iso(r["start_utc"]) + timedelta(minutes=r["minutes"]), r)
                 for r in rows]
        if now is not None:                              # slots already over can't clash any more
            spans = [x for x in spans if x[1] > now]
        mine = [x for x in spans if x[2]["run_id"] == run_id]
        out = []
        for start, end, r in mine:
            for o_start, o_end, o in spans:
                if o["run_id"] != run_id and o_start < end and start < o_end:
                    out.append((r["start_utc"], o["name"]))
        return sorted(set(out))

    def set_day_availability(self, run_id, discord_id, day, keys):
        """Replace this player's ticks for one local day (slot keys starting with 'YYYY-MM-DD')."""
        did = str(discord_id)
        with self.conn:
            self.conn.execute(
                """DELETE FROM availability WHERE run_id = ? AND discord_id = ?
                   AND slot_id IN (SELECT id FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?)""",
                (run_id, did, run_id, day))
            self.conn.execute(                                  # one statement however many slots: the bot waits for it
                "INSERT INTO availability (run_id, discord_id, slot_id) SELECT run_id, ?, id FROM slots "
                "WHERE run_id = ? AND slot_key = ANY(?) ORDER BY slot_key ON CONFLICT DO NOTHING",
                (did, run_id, [key for key in keys if key[:10] == day]))

    def tick_rows(self, run_id, snapshots=True):
        """One row per (slot, player) tick, with the player's roles and prog.

        For a day that has a snapshot, name, roles and prog come from the snapshot taken at that day's
        cutoff, not from the player's current profile. `snapshots=False` always reads the live profile.
        """
        use = 1 if snapshots else 0
        return self.conn.execute(
            """SELECT s.slot_key, p.discord_id,
                      CASE WHEN ds.discord_id IS NOT NULL THEN ds.display_name ELSE p.display_name END AS display_name,
                      CASE WHEN ds.discord_id IS NOT NULL THEN ds.roles ELSE p.roles END AS roles,
                      CASE WHEN ds.discord_id IS NOT NULL THEN ds.prog_index ELSE pp.prog_index END AS prog_index
               FROM availability a
               JOIN slots s ON s.id = a.slot_id
               JOIN players p ON p.discord_id = a.discord_id
               JOIN runs r ON r.id = a.run_id
               LEFT JOIN player_prog pp ON pp.discord_id = a.discord_id AND pp.fight_id = r.fight_id
               LEFT JOIN day_snapshots ds ON ds.run_id = a.run_id AND ds.discord_id = a.discord_id
                    AND ds.day = substr(s.slot_key, 1, 10) AND ? = 1
               WHERE a.run_id = ? ORDER BY s.start_utc, p.discord_id""", (use, run_id)).fetchall()

    # ------------------------------------------------------------ day snapshots

    def snapshot_rows(self, run_id, day):
        """{discord_id: row} of the day's frozen signups (empty when there is no snapshot)."""
        rows = self.conn.execute("SELECT * FROM day_snapshots WHERE run_id = ? AND day = ?", (run_id, day))
        return {r["discord_id"]: r for r in rows}

    def take_snapshot(self, run_id, day, cfg, now, late=False):
        """Freeze the day's signups: every player with a tick that day, with name, roles, prog and the
        effective limits (defaults included). Never overwrites: returns False if one exists already.
        A day nobody signed up for still gets the marker, so taking it again is a no-op.
        """
        with self.conn:
            if self.conn.execute("SELECT snapshot_utc FROM run_days WHERE run_id = ? AND day = ?",
                                 (run_id, day)).fetchone()["snapshot_utc"]:
                return False
            ids = [r["discord_id"] for r in self.conn.execute(
                """SELECT DISTINCT a.discord_id FROM availability a JOIN slots s ON s.id = a.slot_id
                   WHERE a.run_id = ? AND substr(s.slot_key, 1, 10) = ? ORDER BY a.discord_id""", (run_id, day))]
            fight_id = self.run(run_id)["fight_id"]
            for did in ids:
                p = self.get_player(did, fight_id)
                lim = self.get_limits(run_id, did, cfg)
                self.conn.execute(
                    """INSERT INTO day_snapshots (run_id, day, discord_id, display_name, roles, prog_index,
                                                  max_per_day, max_per_run, drop_checkpoints, taken_utc, late,
                                                  character_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, day, did, p["display_name"], p["roles"], p["prog_index"], lim["max_per_day"],
                     lim["max_per_run"], lim["drop_checkpoints"], iso(now), int(late),
                     self._live_character_id(run_id, day, did)))
            self.conn.execute("UPDATE run_days SET snapshot_utc = ?, snapshot_late = ? WHERE run_id = ? AND day = ?",
                              (iso(now), int(late), run_id, day))
        return True

    def clear_snapshot(self, run_id, day):
        with self.conn:
            self.conn.execute("DELETE FROM day_snapshots WHERE run_id = ? AND day = ?", (run_id, day))
            self.conn.execute("UPDATE run_days SET snapshot_utc = NULL, snapshot_late = 0 "
                              "WHERE run_id = ? AND day = ?", (run_id, day))

    def snapshot_candidates(self, now):
        """Days whose cutoff has passed, that were never exported, and have no snapshot yet."""
        return self.conn.execute(
            """SELECT d.*, r.guild_id, r.name AS run_name FROM run_days d JOIN runs r ON r.id = d.run_id
               WHERE r.status IN ('open', 'closed') AND r.mode = 'roles' AND d.snapshot_utc IS NULL
                 AND d.exported_utc IS NULL AND d.cancelled_utc IS NULL AND d.cutoff_utc <= ? ORDER BY d.cutoff_utc, r.id, d.day""", (iso(now),)).fetchall()

    # ------------------------------------------------------------ characters on signups

    def _live_character_id(self, run_id, day, discord_id):
        """The character a player would bring on `day` right now: their pick, else their only character."""
        row = self.conn.execute(
            "SELECT character_id FROM signup_characters WHERE run_id = ? AND day = ? AND discord_id = ?",
            (run_id, day, str(discord_id))).fetchone()
        if row and row["character_id"]:
            return row["character_id"]
        own = self.conn.execute("SELECT id FROM characters WHERE discord_id = ?", (str(discord_id),)).fetchall()
        return own[0]["id"] if len(own) == 1 else None

    def chosen_character(self, run_id, day, discord_id):
        """The `characters` row a player brings on a day, or None. Once the day's snapshot exists the choice
        is the one frozen in it (so adding an alt later cannot change a day that already closed)."""
        snap = self.conn.execute(
            "SELECT character_id FROM day_snapshots WHERE run_id = ? AND day = ? AND discord_id = ?",
            (run_id, day, str(discord_id))).fetchone()
        char_id = snap["character_id"] if snap else self._live_character_id(run_id, day, discord_id)
        if not char_id:
            return None
        return self.conn.execute("SELECT * FROM characters WHERE id = ?", (char_id,)).fetchone()

    def set_signup_character(self, run_id, days, discord_id, character_id):
        with self.conn:
            self.conn.executemany(
                """INSERT INTO signup_characters (run_id, day, discord_id, character_id) VALUES (?, ?, ?, ?)
                   ON CONFLICT (run_id, day, discord_id) DO UPDATE SET character_id = excluded.character_id""",
                [(run_id, day, str(discord_id), character_id) for day in days])

    def party_member_characters(self, party_id):
        """{discord_id: characters row or None} for a party, using the character each member brought that day."""
        party = self.party(party_id)
        day = party["slot_key"][:10]
        return {m["discord_id"]: self.chosen_character(party["run_id"], day, m["discord_id"])
                for m in self.party_members(party_id)}

    # ------------------------------------------------------------ limits

    def get_limits(self, run_id, discord_id, cfg):
        row = self.conn.execute(
            "SELECT * FROM limits WHERE run_id = ? AND discord_id = ?", (run_id, str(discord_id))).fetchone()
        if row:
            return {"max_per_day": row["max_per_day"], "max_per_run": row["max_per_run"],
                    "drop_checkpoints": row["drop_checkpoints"], "is_default": False}
        return {"max_per_day": cfg["default_max_per_day"], "max_per_run": cfg["default_max_per_run"],
                "drop_checkpoints": 0, "is_default": True}

    def set_limits(self, run_id, discord_id, cfg, *, max_per_day=None, max_per_run=None, drop_checkpoints=None):
        """Partial update on top of the current (or default) limits."""
        cur = self.get_limits(run_id, discord_id, cfg)
        new = (max_per_day if max_per_day is not None else cur["max_per_day"],
               max_per_run if max_per_run is not None else cur["max_per_run"],
               drop_checkpoints if drop_checkpoints is not None else cur["drop_checkpoints"])
        with self.conn:
            self.conn.execute(
                """INSERT INTO limits (run_id, discord_id, max_per_day, max_per_run, drop_checkpoints)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (run_id, discord_id) DO UPDATE SET
                     max_per_day = excluded.max_per_day, max_per_run = excluded.max_per_run,
                     drop_checkpoints = excluded.drop_checkpoints""",
                (run_id, str(discord_id), *new))
        return self.get_limits(run_id, discord_id, cfg)

    # ------------------------------------------------------------ helpers

    # Helper grants and support needs are per server (server_* tables, migration 0030).
    def grant_helper(self, fight_id, guild_id, discord_id, granted_by, now):
        with self.conn:
            self.conn.execute(
                "INSERT INTO server_helper_grants (fight_id, guild_id, discord_id, granted_by, granted_utc) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (fight_id, guild_id, discord_id) DO UPDATE SET "
                "granted_by = excluded.granted_by, granted_utc = excluded.granted_utc",
                (fight_id, str(guild_id), str(discord_id), str(granted_by), iso(now)))

    def revoke_helper(self, fight_id, guild_id, discord_id):
        with self.conn:
            cur = self.conn.execute(
                "DELETE FROM server_helper_grants WHERE fight_id = ? AND guild_id = ? AND discord_id = ?",
                (fight_id, str(guild_id), str(discord_id)))
        return cur.rowcount > 0

    def helper_ids(self, fight_id, guild_id):
        rows = self.conn.execute(
            "SELECT discord_id FROM server_helper_grants WHERE fight_id = ? AND guild_id = ?",
            (fight_id, str(guild_id))).fetchall()
        return {r["discord_id"] for r in rows}

    def set_helper_role(self, fight_id, guild_id, role_id, set_by, now):
        with self.conn:
            self.conn.execute(
                "INSERT INTO helper_roles (fight_id, guild_id, role_id, set_by, set_utc) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (fight_id, guild_id) DO UPDATE SET role_id = excluded.role_id, set_by = excluded.set_by, "
                "set_utc = excluded.set_utc", (fight_id, str(guild_id), str(role_id), str(set_by), iso(now)))

    def clear_helper_role(self, fight_id, guild_id):
        with self.conn:
            cur = self.conn.execute("DELETE FROM helper_roles WHERE fight_id = ? AND guild_id = ?",
                                    (fight_id, str(guild_id)))
        return cur.rowcount > 0

    def helper_role(self, fight_id, guild_id):
        """The Discord role id (int) whose members are helpers for this fight in this server, or None."""
        row = self.conn.execute("SELECT role_id FROM helper_roles WHERE fight_id = ? AND guild_id = ?",
                                (fight_id, str(guild_id))).fetchone()
        return int(row["role_id"]) if row else None

    def set_support_need(self, fight_id, guild_id, discord_id, helpers, required, set_by, now):
        with self.conn:
            self.conn.execute(
                "INSERT INTO server_support_needs (fight_id, guild_id, discord_id, helpers, required, set_by, set_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (fight_id, guild_id, discord_id) DO UPDATE SET "
                "helpers = excluded.helpers, required = excluded.required, set_by = excluded.set_by, "
                "set_utc = excluded.set_utc",
                (fight_id, str(guild_id), str(discord_id), int(helpers), bool(required), str(set_by), iso(now)))

    def clear_support_need(self, fight_id, guild_id, discord_id):
        with self.conn:
            cur = self.conn.execute(
                "DELETE FROM server_support_needs WHERE fight_id = ? AND guild_id = ? AND discord_id = ?",
                (fight_id, str(guild_id), str(discord_id)))
        return cur.rowcount > 0

    def support_needs(self, fight_id, guild_id):
        """{discord_id: {"helpers": n, "required": bool}} of one server."""
        rows = self.conn.execute(
            "SELECT discord_id, helpers, required FROM server_support_needs WHERE fight_id = ? AND guild_id = ?",
            (fight_id, str(guild_id))).fetchall()
        return {r["discord_id"]: {"helpers": r["helpers"], "required": bool(r["required"])} for r in rows}

    # Two players the organizers want in one party (migration 0041).
    def pairs(self, run_id):
        return self.conn.execute("SELECT * FROM player_pairs WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()

    def add_pair(self, run_id, one, other, days, by, now):
        """Save a pair (again: its days change)."""
        a, b = sorted((str(one), str(other)))
        with self.conn:
            self.conn.execute(
                "INSERT INTO player_pairs (run_id, a_id, b_id, days, made_by, made_utc) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (run_id, a_id, b_id) DO UPDATE SET days = excluded.days, made_by = excluded.made_by, "
                "made_utc = excluded.made_utc", (run_id, a, b, ",".join(days), str(by), iso(now)))

    def remove_pair(self, run_id, pair_id):
        with self.conn:
            self.conn.execute("DELETE FROM player_pairs WHERE run_id = ? AND id = ?", (run_id, pair_id))

    def remove_pairs(self, run_id, ids):
        """Returns how many were still there."""
        with self.conn:
            return sum(self.conn.execute("DELETE FROM player_pairs WHERE run_id = ? AND id = ?", (run_id, i)).rowcount
                       for i in ids)

    # ------------------------------------------------------------ parties / drafts

    def previous_unmatched(self, run, day=None):
        """Players who ticked slots last time but got no party. Used for the solver's priority bonus.

        With `day`, "last time" is the latest earlier day of the same run that has approved (confirmed) parties.
        Without one (or when no earlier day has any) it is the previous run of this fight that has some.

        Derived from stored data only, so exporting the same day twice gives the same input
        (which keeps the draft fingerprint stable).
        """
        if day:
            prev = self.conn.execute(
                """SELECT MAX(substr(s.slot_key, 1, 10)) AS d FROM parties p JOIN slots s ON s.id = p.slot_id
                   WHERE p.run_id = ? AND p.status IN ('confirmed', 'done')
                     AND substr(s.slot_key, 1, 10) < ?""", (run["id"], day)).fetchone()["d"]
            if prev:
                ticked = {r["discord_id"] for r in self.conn.execute(
                    """SELECT DISTINCT a.discord_id FROM availability a JOIN slots s ON s.id = a.slot_id
                       WHERE a.run_id = ? AND substr(s.slot_key, 1, 10) = ?""", (run["id"], prev))}
                seated = {r["discord_id"] for r in self.conn.execute(
                    """SELECT DISTINCT m.discord_id FROM party_members m JOIN parties p ON p.id = m.party_id
                       JOIN slots s ON s.id = p.slot_id
                       WHERE p.run_id = ? AND p.status IN ('confirmed', 'done')
                         AND substr(s.slot_key, 1, 10) = ?""", (run["id"], prev))}
                return ticked - seated
        prev = self.conn.execute(
            """SELECT r.id FROM runs r
               WHERE r.guild_id = ? AND r.fight_id = ? AND r.id < ? AND r.is_test = 0
                 AND EXISTS (SELECT 1 FROM parties p WHERE p.run_id = r.id AND p.status IN ('confirmed', 'done'))
               ORDER BY r.id DESC LIMIT 1""", (run["guild_id"], run["fight_id"], run["id"])).fetchone()
        if not prev:
            return set()
        ticked = {r["discord_id"] for r in self.conn.execute(
            "SELECT DISTINCT discord_id FROM availability WHERE run_id = ?", (prev["id"],))}
        seated = {r["discord_id"] for r in self.conn.execute(
            """SELECT DISTINCT m.discord_id FROM party_members m JOIN parties p ON p.id = m.party_id
               WHERE p.run_id = ? AND p.status IN ('confirmed', 'done')""", (prev["id"],))}
        return ticked - seated

    def replace_draft(self, run_id, parties, notes, day=None, no_party=(), almost=()):
        """Swap in a new draft. `parties`: [{slot_key, party_index, target_idx, members: [...]}].

        With `day`, only that day's draft parties (and notes) are replaced; other days are untouched.
        `no_party`: [(discord_id, code, roles)], why each player of that day has no party (kept per day only).
        `almost`: [{slot_key, target_idx, members, open_roles}], the almost-full parties the solver suggests.
        Refuses if any party already in scope is confirmed or done.
        """
        slot_ids = {r["slot_key"]: r["id"] for r in self.run_slots(run_id)}
        in_day = "AND slot_id IN (SELECT id FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?)"
        scope = (run_id, run_id, day) if day else (run_id,)
        with self.conn:
            locked = self.conn.execute(
                f"SELECT COUNT(*) FROM parties WHERE run_id = ? AND status != 'draft' {in_day if day else ''}",
                scope).fetchone()[0]
            if locked:
                raise DraftConflict()
            self.conn.execute(
                f"DELETE FROM parties WHERE run_id = ? AND status = 'draft' {in_day if day else ''}", scope)
            if day:
                self.conn.execute("DELETE FROM draft_notes WHERE run_id = ? AND kind = 'slot' "
                                  "AND substr(ref, 1, 10) = ?", (run_id, day))
                self.conn.execute(
                    """DELETE FROM draft_notes WHERE run_id = ? AND kind = 'player' AND ref IN
                       (SELECT a.discord_id FROM availability a JOIN slots s ON s.id = a.slot_id
                        WHERE a.run_id = ? AND substr(s.slot_key, 1, 10) = ?)""", (run_id, run_id, day))
            else:
                self.conn.execute("DELETE FROM draft_notes WHERE run_id = ?", (run_id,))
            for table in ("draft_no_party", "draft_almost_full"):
                self.conn.execute(f"DELETE FROM {table} WHERE run_id = ?" + (" AND day = ?" if day else ""),
                                  (run_id, day) if day else (run_id,))
            self.conn.executemany(
                "INSERT INTO draft_almost_full (run_id, day, slot_id, target_idx, members, open_roles) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(run_id, pa["slot_key"][:10], slot_ids[pa["slot_key"]], pa["target_idx"], json.dumps(pa["members"]),
                  ",".join(pa["open_roles"])) for pa in almost])
            if day:
                self.conn.executemany("INSERT INTO draft_no_party (run_id, day, discord_id, code, roles) "
                                      "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                                      [(run_id, day, did, code, ",".join(roles)) for did, code, roles in no_party])
            for pa in parties:
                self._add_draft_party(run_id, slot_ids[pa["slot_key"]], pa["party_index"], pa["target_idx"], pa["members"])
            self.conn.executemany(
                "INSERT INTO draft_notes (run_id, kind, ref, text) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (run_id, kind, ref) DO UPDATE SET text = excluded.text",
                [(run_id, kind, ref, text) for kind, ref, text in notes])

    def _add_draft_party(self, run_id, slot_id, index, target_idx, members):
        party_id = self.conn.execute(
            "INSERT INTO parties (run_id, slot_id, party_index, status, target_idx) "
            "VALUES (?, ?, ?, 'draft', ?) RETURNING id", (run_id, slot_id, index, target_idx)).fetchone()["id"]
        self.conn.executemany(
            """INSERT INTO party_members (party_id, discord_id, role, is_helper, placed_down, distance)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(party_id, m["discord_id"], m["role"], int(m["helper"]), int(m["placed_down"]),
              int(m["distance"])) for m in members])

    def almost_full(self, run_id, day):
        """The almost-full parties suggested for the day and not added to its draft, in time order."""
        return self.conn.execute(
            """SELECT a.*, s.slot_key, s.start_utc FROM draft_almost_full a JOIN slots s ON s.id = a.slot_id
               WHERE a.run_id = ? AND a.day = ? ORDER BY s.start_utc, a.id""", (run_id, day)).fetchall()

    def add_almost_full(self, run_id, day, ids):
        """Turn suggestions into draft parties. Returns how many: one that is already added (or replaced by a newer
        draft) is skipped, so two organizers pressing at once add it once."""
        n = 0
        with self.conn:
            for sid in ids:
                row = self.conn.execute("DELETE FROM draft_almost_full WHERE id = ? AND run_id = ? AND day = ? "
                                        "RETURNING *", (int(sid), run_id, day)).fetchone()
                if row is None:
                    continue
                members = json.loads(row["members"])
                index = self.conn.execute("SELECT COALESCE(MAX(party_index), -1) + 1 AS n FROM parties WHERE slot_id = ?",
                                          (row["slot_id"],)).fetchone()["n"]
                self._add_draft_party(run_id, row["slot_id"], index, row["target_idx"], members)
                self.conn.executemany("DELETE FROM draft_no_party WHERE run_id = ? AND day = ? AND discord_id = ?",
                                      [(run_id, day, m["discord_id"]) for m in members])
                n += 1
        return n

    def parties(self, run_id):
        return self.conn.execute(
            """SELECT p.*, s.slot_key, s.start_utc FROM parties p JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? ORDER BY s.start_utc, p.party_index""", (run_id,)).fetchall()

    def parties_of_slot(self, slot_id):
        """Every party of a slot, draft or approved, in party order."""
        return self.conn.execute("SELECT * FROM parties WHERE slot_id = ? ORDER BY party_index", (slot_id,)).fetchall()

    def party_members(self, party_id):
        return self.conn.execute(
            "SELECT * FROM party_members WHERE party_id = ? ORDER BY role, discord_id", (party_id,)).fetchall()

    def player_parties(self, run_id, discord_id, statuses=("confirmed", "done")):
        marks = ",".join("?" for _ in statuses)
        return self.conn.execute(
            f"""SELECT s.slot_key, s.start_utc, s.minutes, p.party_index, p.status, m.role,
                       p.id AS party_id, p.thread_id, p.slot_id
                FROM party_members m JOIN parties p ON p.id = m.party_id JOIN slots s ON s.id = p.slot_id
                WHERE p.run_id = ? AND m.discord_id = ? AND p.status IN ({marks}) ORDER BY s.start_utc""",
            (run_id, str(discord_id), *statuses)).fetchall()

    def draft_notes(self, run_id):
        return self.conn.execute(
            "SELECT kind, ref, text FROM draft_notes WHERE run_id = ? ORDER BY kind, ref", (run_id,)).fetchall()

    def no_party_rows(self, run_id, day):
        """Who the day's draft left without a party, and why."""
        return self.conn.execute(
            "SELECT n.*, p.display_name FROM draft_no_party n LEFT JOIN players p ON p.discord_id = n.discord_id "
            "WHERE n.run_id = ? AND n.day = ? ORDER BY lower(p.display_name), n.discord_id", (run_id, day)).fetchall()

    def no_party_row(self, run_id, day, discord_id):
        return self.conn.execute("SELECT * FROM draft_no_party WHERE run_id = ? AND day = ? AND discord_id = ?",
                                 (run_id, day, str(discord_id))).fetchone()

    # ------------------------------------------------------------ running the solver (bot/solver_run.py)

    def solver_settings(self):
        """(mode, wait_minutes), bot-wide."""
        row = self.conn.execute("SELECT mode, wait_minutes FROM solver_settings WHERE id = 1").fetchone()
        return SolverSettings(row["mode"], row["wait_minutes"]) if row else SolverSettings("request", 60)

    def set_solver_settings(self, mode, wait_minutes):
        """Save both. Days still waiting are forgotten when the mode changes, so the new mode decides about them."""
        with self.conn:
            if self.solver_settings().mode != mode:
                self.conn.execute("DELETE FROM solver_requests WHERE state = 'waiting'")
            self.conn.execute(
                "INSERT INTO solver_settings (id, mode, wait_minutes) VALUES (1, ?, ?) ON CONFLICT (id) DO UPDATE "
                "SET mode = excluded.mode, wait_minutes = excluded.wait_minutes", (mode, wait_minutes))

    def solver_requests(self, state=None):
        return self.conn.execute("SELECT * FROM solver_requests WHERE ?::text IS NULL OR state = ? "
                                 "ORDER BY due_utc, run_id, day", (state, state)).fetchall()

    def solver_request(self, run_id, day):
        return self.conn.execute("SELECT * FROM solver_requests WHERE run_id = ? AND day = ?", (run_id, day)).fetchone()

    def set_solver_request(self, run_id, day, state, now, due=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO solver_requests (run_id, day, state, due_utc, created_utc) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (run_id, day) DO UPDATE SET state = excluded.state, due_utc = excluded.due_utc",
                (run_id, day, state, iso(due) if due else None, iso(now)))

    def drop_solver_request(self, run_id, day):
        with self.conn:
            self.conn.execute("DELETE FROM solver_requests WHERE run_id = ? AND day = ?", (run_id, day))

    def solver_drafts_waiting(self):
        """Days the solver ran for whose draft nobody has approved yet."""
        return self.conn.execute(
            """SELECT d.*, r.guild_id, r.name AS run_name FROM solver_requests q
               JOIN run_days d ON d.run_id = q.run_id AND d.day = q.day JOIN runs r ON r.id = q.run_id
               WHERE q.state = 'done' AND d.exported_utc IS NOT NULL AND d.cancelled_utc IS NULL
                 AND r.status IN ('open', 'closed')
                 AND EXISTS (SELECT 1 FROM parties p JOIN slots s ON s.id = p.slot_id
                             WHERE p.run_id = q.run_id AND p.status = 'draft' AND substr(s.slot_key, 1, 10) = q.day)
               ORDER BY d.day, r.id""").fetchall()

    # ------------------------------------------------------------ approving and posting parties

    def day_party_counts(self, run_id, day):
        """(draft parties, approved parties) on one day."""
        row = self.conn.execute(
            """SELECT COUNT(*) FILTER (WHERE p.status = 'draft') AS d,
                      COUNT(*) FILTER (WHERE p.status != 'draft') AS c
               FROM parties p JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? AND substr(s.slot_key, 1, 10) = ?""", (run_id, day)).fetchone()
        return row["d"], row["c"]

    def days_with_draft(self, run_id):
        """Days (sorted) that have at least one party still in draft."""
        rows = self.conn.execute(
            """SELECT DISTINCT substr(s.slot_key, 1, 10) AS day FROM parties p JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? AND p.status = 'draft' ORDER BY day""", (run_id,))
        return [r["day"] for r in rows]

    def confirm_day(self, run_id, day):
        """Draft -> confirmed for one day's parties. Returns how many parties changed."""
        with self.conn:
            drafts = self.conn.execute(
                """SELECT * FROM parties WHERE run_id = ? AND status = 'draft'
                   AND slot_id IN (SELECT id FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?)""",
                (run_id, run_id, day)).fetchall()
            for p in drafts:                       # freeze the solver's version before anyone edits it
                self.conn.execute(
                    """INSERT INTO party_originals (party_id, run_id, slot_id, taken_utc, target_idx, members_json)
                       VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (party_id) DO NOTHING""",
                    (p["id"], run_id, p["slot_id"], iso(datetime.now(timezone.utc)), p["target_idx"],
                     json.dumps([_member_dict(m) for m in self.party_members(p["id"])])))
            cur = self.conn.execute(
                """UPDATE parties SET status = 'confirmed' WHERE run_id = ? AND status = 'draft'
                   AND slot_id IN (SELECT id FROM slots WHERE run_id = ? AND substr(slot_key, 1, 10) = ?)""",
                (run_id, run_id, day))
        return cur.rowcount

    def approved_slots(self, run_id, day):
        """Slots of the day that have approved parties, each with its parties and members, in time order."""
        out = []
        for s in self.slots_on(run_id, day):
            parties = self.conn.execute(
                "SELECT * FROM parties WHERE slot_id = ? AND status IN ('confirmed', 'done') ORDER BY party_index",
                (s["id"],)).fetchall()
            if parties:
                out.append((s, [(p, self.party_members(p["id"])) for p in parties]))
        return out

    def approved_parties_of_slot(self, slot_id):
        return self.conn.execute(
            "SELECT * FROM parties WHERE slot_id = ? AND status IN ('confirmed', 'done') ORDER BY party_index",
            (slot_id,)).fetchall()

    def set_slot_thread(self, slot_id, thread_id):
        with self.conn:
            self.conn.execute("UPDATE slots SET thread_id = ? WHERE id = ?", (str(thread_id), slot_id))

    def set_party_thread(self, party_id, thread_id):
        with self.conn:
            self.conn.execute("UPDATE parties SET thread_id = ? WHERE id = ?", (str(thread_id), party_id))

    def party_thread_id(self, party):
        """The thread a party lives in: its own, else (parties posted before per-party threads) its slot's."""
        if party["thread_id"]:
            return party["thread_id"]
        if "slot_thread_id" in party.keys():
            return party["slot_thread_id"]
        row = self.conn.execute("SELECT thread_id FROM slots WHERE id = ?", (party["slot_id"],)).fetchone()
        return row["thread_id"] if row else None

    def party_prompt(self, party_id):
        """The Confirm message in a party's own thread, or None."""
        return self.conn.execute("SELECT * FROM party_confirm_prompts WHERE party_id = ?", (party_id,)).fetchone()

    def party_prompts_of_slot(self, slot_id):
        return self.conn.execute(
            """SELECT c.* FROM party_confirm_prompts c JOIN parties p ON p.id = c.party_id
               WHERE p.slot_id = ? ORDER BY p.party_index""", (slot_id,)).fetchall()

    def save_party_prompt(self, party_id, channel_id, message_id, now, reminded=False):
        """Remember the live Confirm message of a party; the reminder mark survives a repost unless set again."""
        with self.conn:
            self.conn.execute(
                """INSERT INTO party_confirm_prompts (party_id, channel_id, message_id, posted_utc, reminded_utc)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT (party_id) DO UPDATE SET channel_id = excluded.channel_id,
                   message_id = excluded.message_id, posted_utc = excluded.posted_utc,
                   reminded_utc = COALESCE(excluded.reminded_utc, party_confirm_prompts.reminded_utc)""",
                (party_id, str(channel_id), str(message_id), iso(now), iso(now) if reminded else None))

    def guild_cleanup_days(self, guild_id):
        """This server's /settings thread_cleanup_days (0 = never), or None when unset."""
        row = self.conn.execute("SELECT thread_cleanup_days FROM guild_settings WHERE guild_id = ?",
                                (str(guild_id),)).fetchone()
        return row["thread_cleanup_days"] if row else None

    def guild_lyrics(self, guild_id):
        """This server's /settings lyrics source (playlist URL or artist name), or None."""
        row = self.conn.execute("SELECT lyrics_source FROM guild_settings WHERE guild_id = ?",
                                (str(guild_id),)).fetchone()
        return row["lyrics_source"] if row else None

    def set_guild_lyrics(self, guild_id, source):
        with self.conn:
            self.conn.execute("INSERT INTO guild_settings (guild_id) VALUES (?) ON CONFLICT DO NOTHING", (str(guild_id),))
            self.conn.execute("UPDATE guild_settings SET lyrics_source = ? WHERE guild_id = ?", (source, str(guild_id)))

    def all_guild_lyrics(self):
        return [(r["guild_id"], r["lyrics_source"]) for r in self.conn.execute(
            "SELECT guild_id, lyrics_source FROM guild_settings WHERE lyrics_source IS NOT NULL ORDER BY guild_id")]

    def set_guild_cleanup_days(self, guild_id, days):
        with self.conn:
            self.conn.execute("INSERT INTO guild_settings (guild_id) VALUES (?) ON CONFLICT DO NOTHING", (str(guild_id),))
            self.conn.execute("UPDATE guild_settings SET thread_cleanup_days = ? WHERE guild_id = ?",
                              (days, str(guild_id)))

    # ---------------------------------------------------------------- Discord actions waiting on a permission

    def add_retry(self, kind, key, guild_id, channel_id, what, payload, error, now, next_try, renew=False):
        """Store a failed action, or count another failure of a stored one (payload replaced by the caller's merge;
        `renew` restarts its age, for new work merged in). Returns True when it is new."""
        with self.conn:
            row = self.conn.execute("SELECT id FROM discord_retries WHERE kind = ? AND key = ?",
                                    (kind, str(key))).fetchone()
            if row:
                self.conn.execute("""UPDATE discord_retries SET attempts = attempts + 1, next_utc = ?, last_error = ?,
                                     payload = ?, what = ?, channel_id = ?,
                                     created_utc = CASE WHEN ? THEN ? ELSE created_utc END WHERE id = ?""",
                                  (iso(next_try), error, payload, what,
                                   None if channel_id is None else str(channel_id), bool(renew), iso(now), row["id"]))
                return False
            self.conn.execute("""INSERT INTO discord_retries (kind, key, guild_id, channel_id, what, payload,
                                     created_utc, next_utc, last_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                              (kind, str(key), None if guild_id is None else str(guild_id),
                               None if channel_id is None else str(channel_id), what, payload, iso(now),
                               iso(next_try), error))
            return True

    def retry(self, kind, key):
        return self.conn.execute("SELECT * FROM discord_retries WHERE kind = ? AND key = ?",
                                 (kind, str(key))).fetchone()

    def retry_by_id(self, retry_id):
        return self.conn.execute("SELECT * FROM discord_retries WHERE id = ?", (retry_id,)).fetchone()

    def retries_of(self, guild_id):
        return self.conn.execute("SELECT * FROM discord_retries WHERE guild_id IS NOT DISTINCT FROM ? ORDER BY id",
                                 (None if guild_id is None else str(guild_id),)).fetchall()

    def retries_due(self, now, guild_id=None, force=False):
        """Due actions (all of one server's with `force`, for /settings retry)."""
        if force:
            return self.retries_of(guild_id)
        return self.conn.execute("SELECT * FROM discord_retries WHERE next_utc <= ? ORDER BY id",
                                 (iso(now),)).fetchall()

    def retries_in(self, guild_id, channel_id):
        """How many actions wait on a permission in this channel."""
        return self.conn.execute(
            """SELECT COUNT(*) AS n FROM discord_retries
               WHERE guild_id IS NOT DISTINCT FROM ? AND channel_id IS NOT DISTINCT FROM ?""",
            (None if guild_id is None else str(guild_id), None if channel_id is None else str(channel_id))).fetchone()["n"]

    def postpone_retry(self, retry_id, next_try, error):
        with self.conn:
            self.conn.execute("UPDATE discord_retries SET attempts = attempts + 1, next_utc = ?, last_error = ? "
                              "WHERE id = ?", (iso(next_try), error, retry_id))

    def forget_retry(self, kind, key):
        """The action was done some other way (a later attempt worked)."""
        with self.conn:
            self.conn.execute("DELETE FROM discord_retries WHERE kind = ? AND key = ?", (kind, str(key)))

    def delete_retry(self, retry_id):
        with self.conn:
            self.conn.execute("DELETE FROM discord_retries WHERE id = ?", (retry_id,))

    def guilds_with_threads(self):
        """Servers (run guild ids, None for runs without one) that have party or slot threads not deleted yet."""
        return [r["guild_id"] for r in self.conn.execute(
            """SELECT DISTINCT r.guild_id FROM runs r JOIN slots s ON s.run_id = r.id
               LEFT JOIN parties p ON p.slot_id = s.id AND p.thread_id IS NOT NULL AND p.thread_deleted_utc IS NULL
               WHERE p.id IS NOT NULL OR (s.thread_id IS NOT NULL AND s.thread_deleted_utc IS NULL)""").fetchall()]

    def party_threads_to_clean(self, guild_id=None, started_before=None):
        """Parties with an own thread not deleted yet, with their slot's timing and the run's server. With
        `started_before` only one server's, and only parties that started or ended by then (any other cannot be due)."""
        where, args = "", []
        if started_before is not None:
            where = " AND r.guild_id IS NOT DISTINCT FROM ? AND (s.start_utc <= ? OR p.ended_utc <= ?)"
            args = [guild_id, iso(started_before), iso(started_before)]
        return self.conn.execute(
            f"""SELECT p.id, p.thread_id, p.ended_utc, p.started_utc, p.run_id, s.slot_key, s.start_utc, s.minutes, s.actual_minutes,
                      r.guild_id
               FROM parties p JOIN slots s ON s.id = p.slot_id JOIN runs r ON r.id = p.run_id
               WHERE p.thread_id IS NOT NULL AND p.thread_deleted_utc IS NULL{where}
               ORDER BY s.start_utc, p.id""", args).fetchall()

    def slot_threads_to_clean(self, guild_id=None, started_before=None):
        """Old shared slot threads not deleted yet, with the run's server (the caller checks every party ended);
        `started_before` as in party_threads_to_clean."""
        where, args = "", []
        if started_before is not None:
            where, args = " AND r.guild_id IS NOT DISTINCT FROM ? AND s.start_utc <= ?", [guild_id, iso(started_before)]
        return self.conn.execute(
            f"""SELECT s.*, r.guild_id FROM slots s JOIN runs r ON r.id = s.run_id
               WHERE s.thread_id IS NOT NULL AND s.thread_deleted_utc IS NULL{where}
               ORDER BY s.start_utc, s.id""", args).fetchall()

    def mark_party_thread_deleted(self, party_id, now):
        with self.conn:
            self.conn.execute("UPDATE parties SET thread_deleted_utc = ? WHERE id = ?", (iso(now), party_id))

    def mark_slot_thread_deleted(self, slot_id, now):
        with self.conn:
            self.conn.execute("UPDATE slots SET thread_deleted_utc = ? WHERE id = ?", (iso(now), slot_id))

    def set_party_message(self, party_id, message_id):
        with self.conn:
            self.conn.execute("UPDATE parties SET message_id = ? WHERE id = ?", (str(message_id), party_id))

    def guild_setting(self, guild_id, key, default=None):
        """A per-server setting set with /settings, or `default` (the .env / config.json value) when unset."""
        if key not in GUILD_SETTING_KEYS:
            raise KeyError(key)
        row = self.conn.execute(f"SELECT {key} FROM guild_settings WHERE guild_id = ?", (str(guild_id),)).fetchone()
        return row[0] if row and row[0] else default

    def set_guild_setting(self, guild_id, key, value):
        """Set one per-server setting; `None` clears it so the default applies again."""
        if key not in GUILD_SETTING_KEYS:
            raise KeyError(key)
        with self.conn:
            self.conn.execute("INSERT INTO guild_settings (guild_id) VALUES (?) ON CONFLICT DO NOTHING", (str(guild_id),))
            self.conn.execute(f"UPDATE guild_settings SET {key} = ? WHERE guild_id = ?",
                              (None if value is None else str(value), str(guild_id)))

    # ------------------------------------------------------------ party ratings and feedback

    def add_party_rating(self, party, voter_id, vote, now):
        """Append a rating (like / dislike) for a whole party; the latest per (voter, party) is current."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO party_ratings (run_id, slot_id, party_id, voter_id, vote, created_utc) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (party["run_id"], party["slot_id"], party["id"], str(voter_id), vote, iso(now)))

    def party_rating(self, party_id, voter_id):
        row = self.conn.execute(
            "SELECT vote FROM party_ratings WHERE party_id = ? AND voter_id = ? ORDER BY created_utc DESC, id DESC LIMIT 1",
            (party_id, str(voter_id))).fetchone()
        return row["vote"] if row else None

    def latest_party_ratings(self, as_of, since=None):
        """Every voter's current rating of each party as of `as_of` (latest row at or before it)."""
        rows = self.conn.execute(
            """SELECT r.* FROM party_ratings r
               WHERE r.created_utc <= ? AND r.id = (
                   SELECT r2.id FROM party_ratings r2 WHERE r2.voter_id = r.voter_id AND r2.party_id = r.party_id
                     AND r2.created_utc <= ? ORDER BY r2.created_utc DESC, r2.id DESC LIMIT 1)
               ORDER BY r.voter_id, r.party_id""", (iso(as_of), iso(as_of))).fetchall()
        return [r for r in rows if since is None or r["created_utc"] >= iso(since)]

    def party_member_ids(self, party_ids):
        """{party_id: [discord ids]} for these parties."""
        party_ids = list(party_ids)
        if not party_ids:
            return {}
        marks = ",".join("?" for _ in party_ids)
        out = {}
        for r in self.conn.execute(f"SELECT party_id, discord_id FROM party_members WHERE party_id IN ({marks}) "
                                   "ORDER BY party_id, discord_id", party_ids).fetchall():
            out.setdefault(r["party_id"], []).append(r["discord_id"])
        return out

    def replace_party_feedback(self, party, reporter_id, category, rows, now):
        """Replace this reporter's feedback of one category for the party (other categories stay).
        `rows`: [(target_id or None, note)]."""
        with self.conn:
            self.conn.execute("DELETE FROM party_feedback WHERE party_id = ? AND reporter_id = ? AND category = ?",
                              (party["id"], str(reporter_id), category))
            for target, note in rows:
                self.conn.execute(
                    "INSERT INTO party_feedback (run_id, slot_id, party_id, reporter_id, target_id, category, note, "
                    "created_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (party["run_id"], party["slot_id"], party["id"], str(reporter_id),
                     None if target is None else str(target), category, note, iso(now)))

    def party_feedback_by(self, party_id, reporter_id):
        return self.conn.execute("SELECT * FROM party_feedback WHERE party_id = ? AND reporter_id = ? ORDER BY id",
                                 (party_id, str(reporter_id))).fetchall()

    def feedback_rows(self, as_of, since=None):
        """Feedback created in (since, as_of], joined with the party's slot, oldest first."""
        rows = self.conn.execute(
            """SELECT f.*, s.slot_key, p.party_index FROM party_feedback f
               JOIN parties p ON p.id = f.party_id JOIN slots s ON s.id = f.slot_id
               WHERE f.created_utc <= ? ORDER BY f.created_utc, f.id""", (iso(as_of),)).fetchall()
        return [r for r in rows if since is None or r["created_utc"] >= iso(since)]

    # ------------------------------------------------------------ held-back reports

    def replace_holdbacks(self, party, reporter_id, rows, now):
        """Save this reporter's reports for a party. `rows`: [(target_id, reason, note)]. A target named again replaces
        the earlier report (and is no longer dismissed); other targets stay. Marks the reporter as having answered."""
        with self.conn:
            for target, reason, note in rows:
                self.conn.execute("DELETE FROM party_holdbacks WHERE party_id = ? AND reporter_id = ? AND target_id = ?",
                                  (party["id"], str(reporter_id), str(target)))
                self.conn.execute(
                    "INSERT INTO party_holdbacks (run_id, slot_id, party_id, reporter_id, target_id, reason, note, "
                    "created_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (party["run_id"], party["slot_id"], party["id"], str(reporter_id), str(target), reason, note, iso(now)))
            self._wrapup(party["id"], reporter_id, False, now)

    def clear_holdbacks(self, party, reporter_id, now):
        """'The party met expectations': drop this reporter's reports for the party and record the answer."""
        with self.conn:
            self.conn.execute("DELETE FROM party_holdbacks WHERE party_id = ? AND reporter_id = ?",
                              (party["id"], str(reporter_id)))
            self._wrapup(party["id"], reporter_id, True, now)

    def _wrapup(self, party_id, reporter_id, nobody, now):
        self.conn.execute(
            "INSERT INTO party_wrapups (party_id, reporter_id, nobody, created_utc) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (party_id, reporter_id) DO UPDATE SET nobody = EXCLUDED.nobody, created_utc = EXCLUDED.created_utc",
            (party_id, str(reporter_id), bool(nobody), iso(now)))

    def set_reached_target(self, party, reporter_id, reached, now):
        """This player's answer to "did the party reach its target?" (kept apart from the held-back answer)."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO party_wrapups (party_id, reporter_id, nobody, reached_target, created_utc) "
                "VALUES (?, ?, NULL, ?, ?) ON CONFLICT (party_id, reporter_id) DO UPDATE SET "
                "reached_target = EXCLUDED.reached_target", (party["id"], str(reporter_id), bool(reached), iso(now)))

    def set_reached_idx(self, party, reporter_id, idx, now):
        """The checkpoint this player says the party got furthest to (kept apart from the other two answers)."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO party_wrapups (party_id, reporter_id, nobody, reached_idx, created_utc) "
                "VALUES (?, ?, NULL, ?, ?) ON CONFLICT (party_id, reporter_id) DO UPDATE SET "
                "reached_idx = EXCLUDED.reached_idx", (party["id"], str(reporter_id), int(idx), iso(now)))

    def reached_idx_answers(self, party_id):
        return [r["reached_idx"] for r in self.conn.execute(
            "SELECT reached_idx FROM party_wrapups WHERE party_id = ? AND reached_idx IS NOT NULL ORDER BY reporter_id",
            (party_id,)).fetchall()]

    # ------------------------------------------------------------ FFLogs jobs

    def enqueue_prog_job(self, character_id, reason, due, now, fight_id=None, party_id=None, window=None,
                         report_code=None):
        """Queue one lookup unless an identical one is already waiting. Returns the job id or None. With
        `report_code` the lookup reads only that report (a log an organizer gave by hand)."""
        dup = self.conn.execute(
            "SELECT id FROM prog_jobs WHERE status = 'queued' AND character_id = ? AND reason = ? "
            "AND fight_id IS NOT DISTINCT FROM ? AND party_id IS NOT DISTINCT FROM ? "
            "AND report_code IS NOT DISTINCT FROM ?",
            (character_id, reason, fight_id, party_id, report_code)).fetchone()
        if dup:
            return None
        with self.conn:
            return self.conn.execute(
                "INSERT INTO prog_jobs (character_id, fight_id, reason, party_id, window_start_utc, window_end_utc, "
                "due_utc, created_utc, report_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (character_id, fight_id, reason, party_id, iso(window[0]) if window else None,
                 iso(window[1]) if window else None, iso(due), iso(now), report_code)).fetchone()["id"]

    def due_prog_jobs(self, reason, now, limit):
        return self.conn.execute(
            "SELECT * FROM prog_jobs WHERE status = 'queued' AND reason = ? AND due_utc <= ? ORDER BY due_utc, id LIMIT ?",
            (reason, iso(now), limit)).fetchall()

    def prog_job(self, job_id):
        return self.conn.execute("SELECT * FROM prog_jobs WHERE id = ?", (job_id,)).fetchone()

    def finish_prog_job(self, job_id, status, now, error=None):
        with self.conn:
            self.conn.execute("UPDATE prog_jobs SET status = ?, finished_utc = ?, last_error = ? WHERE id = ?",
                              (status, iso(now), (error or "")[:300] or None, job_id))

    def retry_prog_job(self, job_id, due, error=None, failed=False, counted=True):
        """Run the job again at `due`: a wait for logs to be uploaded (attempts), or after an FFLogs failure (errors).
        `counted=False`: just wait (FFLogs' hourly budget is spent), neither count goes up."""
        col = "errors" if failed else "attempts"
        bump = f"{col} = {col} + 1, " if counted else ""
        with self.conn:
            self.conn.execute(f"UPDATE prog_jobs SET {bump}due_utc = ?, last_error = ? WHERE id = ?",
                              (iso(due), (error or "")[:300] or None, job_id))

    def rush_party_search(self, party_id, now):
        """Make the party's waiting FFLogs search due now. False when none is waiting."""
        with self.conn:
            return self.conn.execute("UPDATE prog_jobs SET due_utc = ? WHERE party_id = ? AND status = 'queued' "
                                     "AND report_code IS NULL", (iso(now), party_id)).rowcount > 0

    def count_fflogs_find(self, lodestone_id, found, now):
        """A party search listed this character's reports: did they have the party's pulls?"""
        with self.conn:
            self.conn.execute(
                "INSERT INTO fflogs_find_stats (lodestone_id, tried, found, last_utc) VALUES (?, 1, ?, ?) "
                "ON CONFLICT (lodestone_id) DO UPDATE SET tried = fflogs_find_stats.tried + 1, "
                "found = fflogs_find_stats.found + EXCLUDED.found, last_utc = EXCLUDED.last_utc",
                (str(lodestone_id), int(bool(found)), iso(now)))

    def fflogs_find_stats(self, lodestone_ids):
        """{lodestone_id: (tried, found)} for the characters that were ever looked for."""
        ids = [str(i) for i in lodestone_ids]
        if not ids:
            return {}
        return {r["lodestone_id"]: (r["tried"], r["found"]) for r in self.conn.execute(
            "SELECT lodestone_id, tried, found FROM fflogs_find_stats WHERE lodestone_id = ANY(?)", (ids,))}

    def queued_party_searches(self, but=None):
        """How many parties have an FFLogs search waiting (hand-given logs not counted), other than `but`."""
        return self.conn.execute(
            "SELECT COUNT(DISTINCT party_id) FROM prog_jobs WHERE status = 'queued' AND reason = 'party_end' "
            "AND report_code IS NULL AND party_id IS DISTINCT FROM ?", (but,)).fetchone()[0]

    def queued_prog_jobs_of_party(self, party_id):
        return self.conn.execute("SELECT id, attempts, report_code FROM prog_jobs WHERE party_id = ? "
                                 "AND status = 'queued'", (party_id,)).fetchall()

    def fflogs_state_of_players(self, fight_id, discord_ids):
        """{discord_id: {"idx": highest prog map checkpoint of this fight or None, "scanned": any finished scan}}
        over each player's linked characters, for players with at least one character (one query)."""
        if not discord_ids:
            return {}
        marks = ", ".join("?" for _ in discord_ids)
        return {r["discord_id"]: {"idx": r["idx"], "scanned": bool(r["scanned"])} for r in self.conn.execute(
            f"SELECT c.discord_id, MAX(p.checkpoint_idx) AS idx, COUNT(s.lodestone_id) AS scanned "
            f"FROM characters c LEFT JOIN character_progress p ON p.lodestone_id = c.lodestone_id AND p.fight_id = ? "
            f"LEFT JOIN character_scans s ON s.lodestone_id = c.lodestone_id AND s.fflogs_id IS NOT NULL "
            f"WHERE c.discord_id IN ({marks}) GROUP BY c.discord_id",
            (fight_id, *[str(d) for d in discord_ids])).fetchall()}

    def fflogs_checks_queued(self, fight_id, discord_ids):
        """{discord_id: waiting lookups} that can change what FFLogs shows for this fight (one query)."""
        if not discord_ids:
            return {}
        marks = ", ".join("?" for _ in discord_ids)
        return {r["discord_id"]: r["n"] for r in self.conn.execute(
            f"SELECT c.discord_id, COUNT(*) AS n FROM prog_jobs j JOIN characters c ON c.id = j.character_id "
            f"WHERE j.status = 'queued' AND c.discord_id IN ({marks}) "
            f"AND (j.reason IN ('register', 'refresh') OR j.fight_id = ?) GROUP BY c.discord_id",
            (*[str(d) for d in discord_ids], fight_id)).fetchall()}

    def signed_up_players(self):
        """(discord_id, fight_id) of everyone with a slot ticked in an open run that uses prog (not availability-only)."""
        return self.conn.execute(
            "SELECT DISTINCT a.discord_id, r.fight_id FROM availability a JOIN runs r ON r.id = a.run_id "
            "WHERE r.status = 'open' AND r.mode <> 'availability' ORDER BY a.discord_id, r.fight_id").fetchall()

    def last_finished_prog_job(self, character_id, reason):
        """When the character's latest finished job of this reason ended (finished_utc), or None."""
        row = self.conn.execute("SELECT MAX(finished_utc) AS at FROM prog_jobs WHERE character_id = ? AND reason = ? "
                                "AND status = 'done'", (character_id, reason)).fetchone()
        return row["at"] if row else None

    def queued_prog_jobs_of_player(self, discord_id):
        """Waiting FFLogs lookups for a player's characters, with how many scans run before each (registrations
        go before refreshes; party-end lookups have their own lane, so their `ahead` is 0)."""
        return self.conn.execute(
            "SELECT j.*, c.name, c.world, CASE WHEN j.reason = 'party_end' THEN 0 ELSE ("
            "  SELECT COUNT(*) FROM prog_jobs o WHERE o.status = 'queued' AND o.id <> j.id AND ("
            "    (o.reason = j.reason AND (o.due_utc, o.id) < (j.due_utc, j.id))"
            "    OR (j.reason = 'refresh' AND o.reason = 'register' AND o.due_utc <= j.due_utc))) END AS ahead "
            "FROM prog_jobs j JOIN characters c ON c.id = j.character_id "
            "WHERE c.discord_id = ? AND j.status = 'queued' ORDER BY j.id", (str(discord_id),)).fetchall()

    def prog_job_counts(self):
        return {r["status"]: r["n"] for r in self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM prog_jobs GROUP BY status").fetchall()}

    def set_party_fflogs(self, party_id, status, reached_idx, checked, total, now, confidence=None,
                         expected_found=None, report_code=None):
        """A party's FFLogs result. `confidence` ('sure' / 'unsure'), `expected_found` (how many of the party's
        expected players the report had) and `report_code` describe the report the result rests on."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO party_fflogs (party_id, status, reached_idx, members_checked, members_total, checked_utc, "
                "confidence, expected_found, report_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (party_id) DO UPDATE SET status = EXCLUDED.status, "
                "reached_idx = EXCLUDED.reached_idx, members_checked = EXCLUDED.members_checked, "
                "members_total = EXCLUDED.members_total, checked_utc = EXCLUDED.checked_utc, "
                "confidence = EXCLUDED.confidence, expected_found = EXCLUDED.expected_found, "
                "report_code = EXCLUDED.report_code, "
                "notified_utc = NULL, verdict = NULL, verdict_by = NULL, verdict_utc = NULL",   # a new result: post and check again
                (party_id, status, reached_idx, checked, total, iso(now), confidence, expected_found, report_code))

    def set_party_fflogs_members(self, party_id, found):
        """{discord_id: whether any of their characters was in the party's log}; replaces what was stored."""
        with self.conn:
            self.conn.execute("DELETE FROM party_fflogs_members WHERE party_id = ?", (party_id,))
            self.conn.executemany(
                "INSERT INTO party_fflogs_members (party_id, discord_id, in_log) VALUES (?, ?, ?)",
                [(party_id, str(d), int(bool(v))) for d, v in found.items()])

    def party_fflogs_members(self, party_id):
        return {r["discord_id"]: bool(r["in_log"]) for r in self.conn.execute(
            "SELECT discord_id, in_log FROM party_fflogs_members WHERE party_id = ?", (party_id,)).fetchall()}

    def party_fflogs(self, party_id):
        return self.conn.execute("SELECT * FROM party_fflogs WHERE party_id = ?", (party_id,)).fetchone()

    def party_fflogs_to_post(self):
        return self.conn.execute("SELECT party_id FROM party_fflogs WHERE notified_utc IS NULL ORDER BY party_id").fetchall()

    def mark_party_fflogs_posted(self, party_id, now):
        with self.conn:
            self.conn.execute("UPDATE party_fflogs SET notified_utc = ? WHERE party_id = ?", (iso(now), party_id))

    def set_party_fflogs_verdict(self, party_id, verdict, by, now):
        with self.conn:
            return self.conn.execute("UPDATE party_fflogs SET verdict = ?, verdict_by = ?, verdict_utc = ? "
                                     "WHERE party_id = ?", (verdict, str(by), iso(now), party_id)).rowcount == 1

    def set_party_fflogs_link(self, party_id, link, by, now, check):
        with self.conn:
            return self.conn.execute("UPDATE party_fflogs SET manual_link = ?, manual_by = ?, manual_utc = ?, "
                                     "manual_check = ? WHERE party_id = ?",
                                     (link, str(by), iso(now), check, party_id)).rowcount == 1

    def set_party_fflogs_manual_check(self, party_id, check):
        with self.conn:
            self.conn.execute("UPDATE party_fflogs SET manual_check = ? WHERE party_id = ?", (check, party_id))

    # ------------------------------------------------------------ FFLogs prog map (keyed by Lodestone id)

    BEST_FIELDS = ("best_report", "best_fight_id", "best_encounter", "best_phase", "best_phase_abs",
                   "best_intermission", "best_boss_pct", "best_at_utc")

    def progress_of(self, lodestone_id):
        rows = self.conn.execute("SELECT * FROM character_progress WHERE lodestone_id = ?", (lodestone_id,)).fetchall()
        return {r["fight_id"]: r for r in rows}

    def upsert_progress(self, lodestone_id, fight_id, row, now, rank=None, points_hash=None, full=False,
                        seen_reports=None):
        """Merge `row` into the stored progress; nothing ever goes down. Missing keys leave their field alone.
        The best pull (`best_*`) is replaced as a whole by a better one: by `rank(row)` when given (the prog map
        passes one that knows the parts of a split fight), else a later phase or the same phase at a lower boss %.

        `points_hash` is the fingerprint of the prog points the row's checkpoint was scored with. A `full` read (all
        recent reports) made with other points than the stored row's replaces `checkpoint_idx` instead of keeping the
        max, so a reach inflated by older points can drop, but only when that read re-read the report the stored best
        came from (`seen_reports`, the codes it read, less any the character could not be found in, as after a
        rename; None = not known, allowed): a best pull past the newest reports, or
        in an archived report, cannot be rescored, so it is kept. Either way a full read marks the row with
        `points_hash` (it has been looked at with these points, found something or not). An incremental read keeps the
        max and the old mark, so the row stays due a full read. Returns True when the checkpoint was replaced."""
        old = self.progress_of(lodestone_id).get(fight_id)
        cur = {k: old[k] for k in old.keys()} if old else {"kills": 0, "cleared": 0}
        reread = seen_reports is None or not cur.get("best_report") or cur["best_report"] in seen_reports
        replace = bool(full and points_hash and old is not None and cur.get("points_hash") != points_hash
                       and row.get("checkpoint_idx") is not None and reread)
        for key in ("kills", "cleared", "checkpoint_idx"):
            if row.get(key) is not None:
                cur[key] = (row[key] if replace and key == "checkpoint_idx" else
                            max(row[key], cur.get(key) if cur.get(key) is not None else row[key]))
        if points_hash and (old is None or full or cur.get("points_hash") == points_hash):
            cur["points_hash"] = points_hash

        for key in ("last_played_utc", "last_kill_utc"):         # ISO strings of one format: max is the newest
            if row.get(key) is not None:
                cur[key] = max(row[key], cur.get(key) or row[key])

        rank = rank or (lambda r: (r.get("best_phase_abs"),
                                   -(100.0 if r.get("best_boss_pct") is None else r["best_boss_pct"])))
        if row.get("best_phase_abs") is not None and (cur.get("best_phase_abs") is None or rank(row) > rank(cur)):
            cur.update({k: row.get(k) for k in self.BEST_FIELDS})
        cols = ("kills", "cleared", *self.BEST_FIELDS, "checkpoint_idx", "last_played_utc", "last_kill_utc", "points_hash")
        with self.conn:
            self.conn.execute(
                f"INSERT INTO character_progress (lodestone_id, fight_id, {', '.join(cols)}, checked_utc) "
                f"VALUES (?, ?, {', '.join('?' for _ in cols)}, ?) ON CONFLICT (lodestone_id, fight_id) DO UPDATE SET "
                + ", ".join(f"{c} = EXCLUDED.{c}" for c in (*cols, "checked_utc")),
                (lodestone_id, fight_id, *(cur.get(c) for c in cols), iso(now)))
        return replace

    def pass_pulls(self, lodestone_id, fight_id):
        """(passes_hash, {cleanup idx: {(report code, fight no)}}): the stored cleanup passes of one fight."""
        r = self.conn.execute("SELECT passes_hash FROM character_progress WHERE lodestone_id = ? AND fight_id = ?",
                              (lodestone_id, fight_id)).fetchone()
        out = {}
        for p in self.conn.execute("SELECT checkpoint_idx, report_code, fight_no FROM cleanup_passes "
                                   "WHERE lodestone_id = ? AND fight_id = ?", (lodestone_id, fight_id)):
            out.setdefault(p["checkpoint_idx"], set()).add((p["report_code"], p["fight_no"]))
        return (r["passes_hash"] if r else None), out

    def pass_times(self, lodestone_id, fight_id):
        """{cleanup idx: [(report code, start ms)]} of the stored passes whose start is known."""
        out = {}
        for p in self.conn.execute("SELECT checkpoint_idx, report_code, pulled_ms FROM cleanup_passes WHERE "
                                   "lodestone_id = ? AND fight_id = ? AND pulled_ms IS NOT NULL", (lodestone_id, fight_id)):
            out.setdefault(p["checkpoint_idx"], []).append((p["report_code"], p["pulled_ms"]))
        return out

    def pass_counts(self, lodestone_ids, fight_id):
        """{lodestone: {cleanup idx: passes}}, whatever prog points they were counted with. The same pull uploaded in
        two logs starts at the same moment in both and counts once."""
        from .cleanup_passes import SAME_PULL_MS
        out = {}
        for r in self.conn.execute(
                "SELECT lodestone_id, checkpoint_idx, COUNT(*) AS n FROM (SELECT lodestone_id, checkpoint_idx, "
                "report_code, LAG(report_code) OVER w AS before, pulled_ms - LAG(pulled_ms) OVER w AS gap "
                "FROM cleanup_passes WHERE fight_id = ? AND lodestone_id = ANY(?) "
                "WINDOW w AS (PARTITION BY lodestone_id, checkpoint_idx ORDER BY pulled_ms, report_code)) p "
                "WHERE gap IS NULL OR gap > ? OR before = report_code GROUP BY lodestone_id, checkpoint_idx", (fight_id, list(lodestone_ids), SAME_PULL_MS)):
            out.setdefault(r["lodestone_id"], {})[r["checkpoint_idx"]] = r["n"]
        return out

    def save_cleanup_passes(self, lodestone_id, fight_id, passes, points_hash, full):
        """Add pulls that got past cleanup points ({idx: [(code, fight no)]}, or with the pull's
        start in ms as a third item); a pull is stored once per report. A `full` read
        marks the fight counted with `points_hash`, starting over when the stored counts were made with other points."""
        with self.conn:
            if full:
                old = self.conn.execute("SELECT passes_hash FROM character_progress WHERE lodestone_id = ? "
                                        "AND fight_id = ?", (lodestone_id, fight_id)).fetchone()
                if old is not None and old["passes_hash"] != points_hash:
                    self.conn.execute("DELETE FROM cleanup_passes WHERE lodestone_id = ? AND fight_id = ?",
                                      (lodestone_id, fight_id))
            for idx, pulls in passes.items():
                for code, fight_no, *at in pulls:
                    self.conn.execute("INSERT INTO cleanup_passes (lodestone_id, fight_id, checkpoint_idx, report_code, "
                                      "fight_no, pulled_ms) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (lodestone_id, "
                                      "fight_id, checkpoint_idx, report_code, fight_no) DO UPDATE SET "
                                      "pulled_ms = COALESCE(cleanup_passes.pulled_ms, EXCLUDED.pulled_ms)",
                                      (lodestone_id, fight_id, idx, code, fight_no,
                                       int(at[0]) if at and at[0] else None))
            if full:
                self.conn.execute("UPDATE character_progress SET passes_hash = ? WHERE lodestone_id = ? AND fight_id = ?",
                                  (points_hash, lodestone_id, fight_id))

    def cleanup_passes(self, lodestone_ids, fight_id, points_hash):
        """{lodestone: {cleanup idx: passes}} for the characters whose passes were counted with `points_hash`;
        a character left out is not counted (yet)."""
        if not lodestone_ids:
            return {}
        out = {r["lodestone_id"]: {} for r in self.conn.execute(
            "SELECT lodestone_id FROM character_progress WHERE fight_id = ? AND lodestone_id = ANY(?) "
            "AND passes_hash = ?", (fight_id, list(lodestone_ids), points_hash))}
        for lodestone_id, counts in self.pass_counts(lodestone_ids, fight_id).items():
            if lodestone_id in out:
                out[lodestone_id] = counts
        return out

    def fight_dates(self, lodestone_ids, fight_id):
        """{lodestone: {"last_played_utc", "last_kill_utc", "best_at_utc", "kills", "newest_report_start"}}."""
        if not lodestone_ids:
            return {}
        keys = ("last_played_utc", "last_kill_utc", "best_at_utc", "kills", "newest_report_start")
        out = {}
        for r in self.conn.execute("SELECT lodestone_id, last_played_utc, last_kill_utc, best_at_utc, kills "
                                   "FROM character_progress WHERE fight_id = ? AND lodestone_id = ANY(?)",
                                   (fight_id, list(lodestone_ids))):
            out[r["lodestone_id"]] = {**dict.fromkeys(keys), **{k: r[k] for k in keys[:4]}}
        for r in self.conn.execute("SELECT lodestone_id, newest_report_start FROM character_scans "
                                   "WHERE lodestone_id = ANY(?)", (list(lodestone_ids),)):
            out.setdefault(r["lodestone_id"], dict.fromkeys(keys))["newest_report_start"] = r["newest_report_start"]
        return out

    # ------------------------------------------------------------ small lookups used across modules

    def days_with_parties(self, run_id):
        return [r["day"] for r in self.conn.execute(
            """SELECT DISTINCT substr(s.slot_key, 1, 10) AS day FROM parties p JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? ORDER BY day""", (run_id,))]

    def player_display_name(self, discord_id):
        row = self.conn.execute("SELECT display_name FROM players WHERE discord_id = ?", (str(discord_id),)).fetchone()
        return row["display_name"] if row else None

    def run_guild_ids(self):
        """Every server that has an event here."""
        return {r["guild_id"] for r in self.conn.execute("SELECT DISTINCT guild_id FROM runs").fetchall()}

    def play_counts(self, ids):
        """{discord_id: parties played} for `ids`."""
        marks = ", ".join("?" for _ in ids)
        return {r["discord_id"]: r["n"] for r in self.conn.execute(
            f"SELECT discord_id, COUNT(*) AS n FROM play_log WHERE discord_id IN ({marks}) GROUP BY discord_id", ids)}

    def no_show_counts(self, ids):
        """{discord_id: times swapped out or removed as a no-show} for `ids`."""
        marks = ", ".join("?" for _ in ids)
        return {r["player_id"]: r["n"] for r in self.conn.execute(
            f"SELECT player_id, COUNT(*) AS n FROM party_changes WHERE reason_code = 'no_show' "
            f"AND kind IN ('swap', 'remove') AND player_id IN ({marks}) GROUP BY player_id", ids)}

    def signup_ids(self, run_id):
        """Everyone with an availability row in the event."""
        return {r[0] for r in self.conn.execute("SELECT discord_id FROM availability WHERE run_id = ?", (run_id,))}

    # ------------------------------------------------------------ confirmations (bot/confirmations.py)

    def slot(self, slot_id):
        return self.conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()

    def slot_parties_with(self, slot_id, statuses):
        """The slot's parties with one of `statuses`, in party order."""
        marks = ",".join("?" for _ in statuses)
        return self.conn.execute(f"SELECT * FROM parties WHERE slot_id = ? AND status IN ({marks}) ORDER BY party_index",
                                 (slot_id, *statuses)).fetchall()

    def confirmations_of_slot(self, slot_id):
        return self.conn.execute("SELECT * FROM confirmations WHERE slot_id = ?", (slot_id,)).fetchall()

    def add_pending_confirmations(self, run_id, slot_id, ids, now):
        with self.conn:
            for did in ids:
                self.conn.execute("INSERT INTO confirmations (run_id, slot_id, discord_id, status, requested_utc) "
                                  "VALUES (?, ?, ?, 'pending', ?)", (run_id, slot_id, did, iso(now)))

    def answer_confirmation(self, run_id, slot_id, discord_id, status, now, code=None, text=None):
        with self.conn:
            cur = self.conn.execute(
                """UPDATE confirmations SET status = ?, answered_utc = ?, reason_code = ?, reason_text = ?
                   WHERE run_id = ? AND slot_id = ? AND discord_id = ?""",
                (status, iso(now), code, text, run_id, slot_id, discord_id))
            if cur.rowcount == 0:
                self.conn.execute(
                    """INSERT INTO confirmations (run_id, slot_id, discord_id, status, requested_utc, answered_utc,
                                                  reason_code, reason_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, slot_id, discord_id, status, iso(now), iso(now), code, text))

    def forget_confirmations(self, slot_id, ids):
        with self.conn:
            for did in ids:
                self.conn.execute("DELETE FROM confirmations WHERE slot_id = ? AND discord_id = ?", (slot_id, did))

    def confirm_prompts_of_slot(self, slot_id):
        return self.conn.execute("SELECT * FROM confirm_prompts WHERE slot_id = ?", (slot_id,)).fetchall()

    def save_confirm_prompt(self, slot_id, kind, channel_id, message_id, now, reminded_utc):
        with self.conn:
            self.conn.execute("INSERT INTO confirm_prompts (slot_id, kind, channel_id, message_id, posted_utc, "
                              "reminded_utc) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (slot_id, kind) DO UPDATE SET "
                              "channel_id = excluded.channel_id, message_id = excluded.message_id, "
                              "posted_utc = excluded.posted_utc, reminded_utc = excluded.reminded_utc",
                              (slot_id, kind, str(channel_id), str(message_id), iso(now), reminded_utc))

    def slots_with_posted_confirmed_parties(self):
        """Slots (id, start) with a confirmed party that has a thread, on days not cancelled, by start."""
        return self.conn.execute(
            """SELECT DISTINCT s.id, s.start_utc FROM slots s JOIN parties p ON p.slot_id = s.id
               WHERE p.status = 'confirmed' AND (s.thread_id IS NOT NULL OR p.thread_id IS NOT NULL)
                 AND NOT EXISTS (SELECT 1 FROM run_days d WHERE d.run_id = s.run_id
                                 AND d.day = substr(s.slot_key, 1, 10) AND d.cancelled_utc IS NOT NULL)
               ORDER BY s.start_utc, s.id""").fetchall()

    # ------------------------------------------------------------ fights, checkpoints, prog_scores (bot/progscore.py)

    def fight_by_short(self, short):
        return self.conn.execute("SELECT * FROM fights WHERE lower(short_name) = lower(?)", (short,)).fetchone()

    def create_fight(self, name, short):
        """A new fight; a name already taken gets its short name added. Returns its id."""
        if self.conn.execute("SELECT 1 FROM fights WHERE name = ?", (name,)).fetchone():
            name = f"{name} ({short})"
        return self.conn.execute("INSERT INTO fights (name, short_name) VALUES (?, ?) RETURNING id",
                                 (name, short)).fetchone()["id"]

    def replace_checkpoints(self, fight_id, rows):
        """rows: [(idx, phase, name)]."""
        self.conn.execute("DELETE FROM checkpoints WHERE fight_id = ?", (fight_id,))
        self.conn.executemany("INSERT INTO checkpoints (fight_id, idx, phase, name) VALUES (?, ?, ?, ?)",
                              [(fight_id, *r) for r in rows])

    def remap_checkpoints(self, fight_id, encounter, remap):
        """Rewrite every stored checkpoint number that belongs to this fight ({old: new}). Returns rows changed."""
        changed = 0

        def rewrite(select, update, params=()):
            """`select` returns the row's key columns, then the checkpoint number last; `update` takes (new, *key)."""
            nonlocal changed
            for row in self.conn.execute(select, params).fetchall():
                *key, old = tuple(row)
                new = remap.get(old, old)
                if new != old:
                    self.conn.execute(update, (new, *key))
                    changed += 1
        runs = "(SELECT id FROM runs WHERE fight_id = ?)"
        rewrite(f"SELECT run_id, day, discord_id, prog_index FROM day_snapshots "
                f"WHERE prog_index IS NOT NULL AND run_id IN {runs}",
                "UPDATE day_snapshots SET prog_index = ? WHERE run_id = ? AND day = ? AND discord_id = ?", (fight_id,))
        rewrite(f"SELECT id, target_idx FROM parties WHERE target_idx IS NOT NULL AND run_id IN {runs}",
                "UPDATE parties SET target_idx = ? WHERE id = ?", (fight_id,))
        rewrite(f"SELECT party_id, target_idx FROM party_originals WHERE target_idx IS NOT NULL AND run_id IN {runs}",
                "UPDATE party_originals SET target_idx = ? WHERE party_id = ?", (fight_id,))
        rewrite("SELECT discord_id, fight_id, prog_index FROM player_prog WHERE fight_id = ?",
                "UPDATE player_prog SET prog_index = ? WHERE discord_id = ? AND fight_id = ?", (fight_id,))
        if encounter is not None:
            for col in ("confirmed_idx", "latest_idx"):
                rewrite(f"SELECT character_id, {col} FROM prog_scores WHERE encounter = {int(encounter)} "
                        f"AND {col} IS NOT NULL",
                        f"UPDATE prog_scores SET {col} = ? WHERE character_id = ? AND encounter = {int(encounter)}")
        return changed

    def prog_score(self, char_id, encounter):
        return self.conn.execute("SELECT * FROM prog_scores WHERE character_id = ? AND encounter = ?",
                                 (char_id, encounter)).fetchone()

    def prog_scores_of_character(self, char_id):
        return self.conn.execute("SELECT * FROM prog_scores WHERE character_id = ? ORDER BY encounter",
                                 (char_id,)).fetchall()

    def save_prog_state(self, char_id, encounter, state_json, now, only_new=False):
        """Store a character's scorer state; `only_new` leaves an existing row alone."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO prog_scores (character_id, encounter, state, updated_utc) VALUES (?, ?, ?, ?) "
                + ("ON CONFLICT DO NOTHING" if only_new else
                   "ON CONFLICT (character_id, encounter) DO UPDATE SET state = excluded.state, "
                   "updated_utc = excluded.updated_utc"),
                (char_id, encounter, state_json, iso(now)))

    def set_prog_result(self, char_id, encounter, latest_idx, mode, now, confirmed=None):
        """Store a scoring run's highest as `latest`; with `confirmed` ((idx, when)), also the confirmed prog."""
        with self.conn:
            self.conn.execute("UPDATE prog_scores SET latest_idx = ?, latest_mode = ?, latest_utc = ? "
                              "WHERE character_id = ? AND encounter = ?", (latest_idx, mode, iso(now), char_id, encounter))
            if confirmed is not None:
                self.conn.execute("UPDATE prog_scores SET confirmed_idx = ?, confirmed_mode = ?, confirmed_utc = ? "
                                  "WHERE character_id = ? AND encounter = ?",
                                  (confirmed[0], mode, iso(confirmed[1]), char_id, encounter))

    # ------------------------------------------------------------ characters and claims (bot/characters.py)

    def characters_of(self, discord_id):
        return self.conn.execute("SELECT * FROM characters WHERE discord_id = ? ORDER BY id",
                                 (str(discord_id),)).fetchall()

    def character(self, char_id, discord_id=None):
        """A character by row id; with `discord_id`, only if it belongs to that player (else None)."""
        if discord_id is None:
            return self.conn.execute("SELECT * FROM characters WHERE id = ?", (char_id,)).fetchone()
        return self.conn.execute("SELECT * FROM characters WHERE id = ? AND discord_id = ?",
                                 (char_id, str(discord_id))).fetchone()

    def character_named(self, name, world, discord_id=None):
        """A character by name and world (any case); with `discord_id`, only that player's."""
        if discord_id is None:
            return self.conn.execute("SELECT * FROM characters WHERE lower(name) = lower(?) AND lower(world) = lower(?)",
                                     (name, world)).fetchone()
        return self.conn.execute(
            "SELECT * FROM characters WHERE discord_id = ? AND lower(name) = lower(?) AND lower(world) = lower(?)",
            (str(discord_id), name, world)).fetchone()

    def _hand_over_party_searches(self, where, params):
        """A waiting party search is stored under one member's character only to have a row to hang on; before that
        character is deleted (which would cascade the search away), give it to another character of the party's
        members."""
        self.conn.execute(
            f"""UPDATE prog_jobs j SET character_id = (
                    SELECT c.id FROM party_members m JOIN characters c ON c.discord_id = m.discord_id
                    WHERE m.party_id = j.party_id AND NOT ({where}) ORDER BY c.id LIMIT 1)
                WHERE j.reason = 'party_end' AND j.status = 'queued' AND j.report_code IS NULL
                  AND j.character_id IN (SELECT id FROM characters c WHERE {where})
                  AND EXISTS (SELECT 1 FROM party_members m JOIN characters c ON c.discord_id = m.discord_id
                              WHERE m.party_id = j.party_id AND NOT ({where}))""",
            (*params, *params, *params))

    def delete_character(self, char_id, discord_id):
        """True when the player's character was deleted."""
        with self.conn:
            self._hand_over_party_searches("c.id = ?", (char_id,))
            cur = self.conn.execute("DELETE FROM characters WHERE id = ? AND discord_id = ?",
                                    (char_id, str(discord_id)))
        return cur.rowcount > 0

    def claim(self, discord_id):
        return self.conn.execute("SELECT * FROM character_claims WHERE discord_id = ?", (str(discord_id),)).fetchone()

    def start_claim(self, discord_id, name, world, token, now):
        with self.conn:
            self.conn.execute(
                """INSERT INTO character_claims (discord_id, name, world, token, token_utc) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (discord_id) DO UPDATE SET name = excluded.name, world = excluded.world,
                     token = excluded.token, token_utc = excluded.token_utc, last_try_utc = NULL""",
                (str(discord_id), name, world, token, iso(now)))

    def renew_claim(self, discord_id, token, now):
        with self.conn:
            self.conn.execute("UPDATE character_claims SET token = ?, token_utc = ? WHERE discord_id = ?",
                              (token, iso(now), str(discord_id)))

    def touch_claim(self, discord_id, now):
        with self.conn:
            self.conn.execute("UPDATE character_claims SET last_try_utc = ? WHERE discord_id = ?",
                              (iso(now), str(discord_id)))

    def complete_claim(self, discord_id, lodestone_id, name, world, now):
        """Store the verified character (taking it from another player who held it) and end the claim.
        Returns (character row, displaced owner id or None)."""
        did = str(discord_id)
        with self.conn:
            other = self.conn.execute("SELECT discord_id FROM characters WHERE lodestone_id = ? AND discord_id != ?",
                                      (lodestone_id, did)).fetchone()
            if other:
                self._hand_over_party_searches("c.lodestone_id = ?", (lodestone_id,))
                self.conn.execute("DELETE FROM characters WHERE lodestone_id = ?", (lodestone_id,))
            self.conn.execute(
                """INSERT INTO characters (discord_id, lodestone_id, name, world, verified_utc) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (lodestone_id) DO UPDATE SET name = excluded.name, world = excluded.world,
                     verified_utc = excluded.verified_utc""",
                (did, lodestone_id, name, world, iso(now)))
            self.conn.execute("DELETE FROM character_claims WHERE discord_id = ?", (did,))
        row = self.conn.execute("SELECT * FROM characters WHERE lodestone_id = ?", (lodestone_id,)).fetchone()
        return row, (other["discord_id"] if other else None)

    def sync_character(self, char_id, name, world, fflogs_id, now):
        """Store what FFLogs says about a character. Returns the updated row."""
        with self.conn:
            self.conn.execute("UPDATE characters SET name = ?, world = ?, fflogs_id = ?, synced_utc = ? WHERE id = ?",
                              (name, world, fflogs_id, iso(now), char_id))
        return self.character(char_id)

    def characters_with_scores(self, char_ids):
        """{character_id: {"lodestone_id", "scores": {encounter: (confirmed_idx, confirmed_utc)}}}"""
        out = {}
        rows = self.conn.execute(
            "SELECT c.id, c.lodestone_id, s.encounter, s.confirmed_idx, s.confirmed_utc FROM characters c "
            "LEFT JOIN prog_scores s ON s.character_id = c.id WHERE c.id = ANY(?)", (list(char_ids),)).fetchall()
        for r in rows:
            e = out.setdefault(r["id"], {"lodestone_id": r["lodestone_id"], "scores": {}})
            if r["encounter"] is not None:
                e["scores"][r["encounter"]] = (r["confirmed_idx"], r["confirmed_utc"])
        return out

    # ------------------------------------------------------------ trust

    def set_trust_override(self, discord_id, fight_id, level, set_by, now):
        with self.conn:
            self.conn.execute(
                "INSERT INTO trust_overrides (discord_id, fight_id, level, set_by, set_utc) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (discord_id, fight_id) DO UPDATE SET level = EXCLUDED.level, set_by = EXCLUDED.set_by, "
                "set_utc = EXCLUDED.set_utc", (str(discord_id), fight_id, level, str(set_by), iso(now)))

    def clear_trust_override(self, discord_id, fight_id):
        with self.conn:
            cur = self.conn.execute("DELETE FROM trust_overrides WHERE discord_id = ? AND fight_id = ?",
                                    (str(discord_id), fight_id))
        return cur.rowcount > 0

    def trust_overrides(self, ids):
        """{(discord_id, fight_id): 'high' | 'low'}"""
        rows = self.conn.execute("SELECT discord_id, fight_id, level FROM trust_overrides WHERE discord_id = ANY(?)",
                                 ([str(i) for i in ids],)).fetchall()
        return {(r["discord_id"], r["fight_id"]): r["level"] for r in rows}

    # records to check trust with later (trust_records.py)

    def save_pulls(self, lodestone_id, rows, now):
        """Add or complete a character's pulls. A lookup that knows less than an earlier one takes nothing away."""
        keep = ("encounter_id", "started_utc", "duration_s", "phase_abs", "boss_pct", "present")
        with self.conn:
            self.conn.execute(
                "INSERT INTO fflogs_pulls (lodestone_id, report_code, pull_id, fight_id, encounter_id, started_utc, "
                "duration_s, phase_abs, boss_pct, kill, present, checkpoint_idx, points_hash, recorded_utc) "
                "SELECT ?, x.report_code, x.pull_id, x.fight_id, x.encounter_id, x.started_utc, x.duration_s, x.phase_abs, "
                "x.boss_pct, x.kill, x.present, x.checkpoint_idx, x.points_hash, ? FROM jsonb_to_recordset(?::jsonb) AS x("
                "report_code TEXT, pull_id INTEGER, fight_id INTEGER, encounter_id INTEGER, started_utc TEXT, "
                "duration_s INTEGER, phase_abs INTEGER, boss_pct REAL, kill INTEGER, present INTEGER, "
                "checkpoint_idx INTEGER, points_hash TEXT) "
                "ON CONFLICT (lodestone_id, report_code, pull_id) DO UPDATE SET kill = EXCLUDED.kill, "
                + ", ".join(f"{c} = COALESCE(EXCLUDED.{c}, fflogs_pulls.{c})" for c in keep)
                # the checkpoint and the file it was scored with belong together
                + ", checkpoint_idx = CASE WHEN EXCLUDED.points_hash IS NULL THEN fflogs_pulls.checkpoint_idx "
                "ELSE EXCLUDED.checkpoint_idx END, points_hash = COALESCE(EXCLUDED.points_hash, fflogs_pulls.points_hash)",
                (lodestone_id, iso(now), json.dumps(rows)))

    def parties_without_forecast(self, since, now):
        """Confirmed parties that started between `since` and `now`, are still going and have no record of what trust said."""
        return self.conn.execute(
            """SELECT p.*, s.slot_key, s.start_utc FROM parties p JOIN slots s ON s.id = p.slot_id
               JOIN runs r ON r.id = p.run_id
               WHERE p.status = 'confirmed' AND p.ended_utc IS NULL AND r.is_test = 0
                 AND COALESCE(p.started_utc, s.start_utc) BETWEEN ? AND ?
                 AND EXISTS (SELECT 1 FROM party_members m WHERE m.party_id = p.id)
                 AND NOT EXISTS (SELECT 1 FROM party_forecasts f WHERE f.party_id = p.id)
               ORDER BY p.id""", (iso(since), iso(now))).fetchall()

    def progs_of(self, ids, fight_id):
        """{discord_id: prog_index} the players have set for the fight now."""
        return {r["discord_id"]: r["prog_index"] for r in self.conn.execute(
            "SELECT discord_id, prog_index FROM player_prog WHERE fight_id = ? AND discord_id = ANY(?)",
            (fight_id, [str(i) for i in ids]))}

    def save_forecast(self, party_id, rows, now):
        cols = ("discord_id", "role", "is_helper", "target_idx", "prog_idx", "logs_idx", "ready_idx", "max_idx", "trust",
                "trust_level", "trust_events", "kills", "last_played_utc", "rules")
        with self.conn:
            self.conn.executemany(
                f"INSERT INTO party_forecasts (party_id, recorded_utc, {', '.join(cols)}) "
                f"VALUES (?, ?, {', '.join('?' for _ in cols)}) ON CONFLICT DO NOTHING",
                [(party_id, iso(now), *(r.get(c, 0 if c == "is_helper" else None) for c in cols)) for r in rows])

    def last_party_end(self, ids, fight_id, before):
        """{discord_id: ended_utc} of each player's newest ended party of a run of this fight, before `before` (ISO)."""
        rows = self.conn.execute(
            "SELECT m.discord_id, MAX(p.ended_utc) AS ended FROM parties p JOIN runs r ON r.id = p.run_id "
            "JOIN party_members m ON m.party_id = p.id WHERE r.fight_id = ? AND p.ended_utc IS NOT NULL "
            "AND p.ended_utc < ? AND m.discord_id = ANY(?) AND r.is_test = 0 GROUP BY m.discord_id",
            (fight_id, before, [str(i) for i in ids])).fetchall()
        return {r["discord_id"]: r["ended"] for r in rows}

    def grace_inputs(self, ids, fight_id, before, reasons, min_reporters):
        """{discord_id: {"parties", "reported", "reached"}} over parties of runs of this fight that ended before `before`
        (ISO) with the player seated as a non-helper: how many, whether in one of them at least `min_reporters`
        different other players made a not-dismissed report with one of `reasons`, and the furthest checkpoint their
        party-end FFLogs check reached (None if none was checked). Players without such a party are left out."""
        rows = self.conn.execute(
            "SELECT m.discord_id, COUNT(*) AS parties, MAX(f.reached_idx) AS reached, "
            "COALESCE(BOOL_OR((SELECT COUNT(DISTINCT h.reporter_id) FROM party_holdbacks h WHERE h.party_id = p.id "
            "AND h.target_id = m.discord_id AND h.reporter_id <> m.discord_id AND h.reason = ANY(?) "
            "AND h.dismissed_utc IS NULL AND h.created_utc < ?) >= ?), FALSE) AS reported "
            "FROM parties p JOIN runs r ON r.id = p.run_id JOIN party_members m ON m.party_id = p.id "
            "LEFT JOIN party_fflogs f ON f.party_id = p.id "
            "WHERE r.fight_id = ? AND p.ended_utc IS NOT NULL AND p.ended_utc < ? AND m.is_helper = 0 "
            "AND m.discord_id = ANY(?) AND r.is_test = 0 GROUP BY m.discord_id",
            (list(reasons), before, min_reporters, fight_id, before, [str(i) for i in ids])).fetchall()
        return {r["discord_id"]: {"parties": r["parties"], "reported": bool(r["reported"]), "reached": r["reached"]}
                for r in rows}

    def trust_inputs(self, ids, before):
        """Everything trust is computed from, for every fight, as known before `before` (ISO):
        claims: one per (run, player), the run's latest snapshot day; parties: ended parties with an FFLogs check;
        holdbacks: reports that were not dismissed."""
        ids = [str(i) for i in ids]
        claims = self.conn.execute(
            "SELECT DISTINCT ON (s.run_id, s.discord_id) s.run_id, r.fight_id, s.discord_id, s.day, s.prog_index, "
            "s.taken_utc, s.character_id FROM day_snapshots s JOIN runs r ON r.id = s.run_id "
            "WHERE s.discord_id = ANY(?) AND s.taken_utc < ? AND r.is_test = 0 "
            "ORDER BY s.run_id, s.discord_id, s.day DESC",
            (ids, before)).fetchall()
        parties = self.conn.execute(
            "SELECT p.run_id, r.fight_id, m.discord_id, p.target_idx, f.reached_idx, p.ended_utc, "
            "substr(sl.slot_key, 1, 10) AS day FROM parties p JOIN runs r ON r.id = p.run_id "
            "JOIN slots sl ON sl.id = p.slot_id JOIN party_members m ON m.party_id = p.id "
            "JOIN party_fflogs f ON f.party_id = p.id WHERE m.discord_id = ANY(?) AND p.ended_utc IS NOT NULL "
            "AND p.ended_utc < ? AND f.reached_idx IS NOT NULL AND r.is_test = 0 "
            # a no-show the log doesn't have gets nothing from the party (no member rows: checked before they existed)
            "AND NOT EXISTS (SELECT 1 FROM party_fflogs_members fm WHERE fm.party_id = p.id "
            "                AND fm.discord_id = m.discord_id AND fm.in_log = 0 "
            "                AND EXISTS (SELECT 1 FROM party_holdbacks h WHERE h.party_id = p.id "
            "                            AND h.target_id = m.discord_id AND h.reason = 'late_noshow' "
            "                            AND h.dismissed_utc IS NULL)) "
            "ORDER BY p.ended_utc, p.id", (ids, before)).fetchall()
        holdbacks = self.conn.execute(
            "SELECT h.run_id, r.fight_id, h.target_id, h.reason FROM party_holdbacks h JOIN runs r ON r.id = h.run_id "
            "WHERE h.target_id = ANY(?) AND h.dismissed_utc IS NULL AND h.created_utc < ? AND r.is_test = 0 "
            "ORDER BY h.created_utc, h.id",
            (ids, before)).fetchall()
        return {"claims": claims, "parties": parties, "holdbacks": holdbacks}

    def player_reach(self, discord_id):
        """{fight_id: progress row}: the best row per fight over the characters the player has linked now."""
        rows = self.conn.execute(
            "SELECT p.* FROM character_progress p JOIN characters c ON c.lodestone_id = p.lodestone_id "
            "WHERE c.discord_id = ?", (str(discord_id),)).fetchall()
        best = {}

        def key(r):
            return (r["cleared"], -1 if r["checkpoint_idx"] is None else r["checkpoint_idx"],
                    -1 if r["best_phase_abs"] is None else r["best_phase_abs"],
                    -(100.0 if r["best_boss_pct"] is None else r["best_boss_pct"]))
        for r in rows:
            if r["fight_id"] not in best or key(r) > key(best[r["fight_id"]]):
                best[r["fight_id"]] = r
        return best

    def character_scan(self, lodestone_id):
        return self.conn.execute("SELECT * FROM character_scans WHERE lodestone_id = ?", (lodestone_id,)).fetchone()

    def save_scan(self, lodestone_id, fflogs_id, newest_report_start, now):
        """Record a finished scan. The newest report seen only moves forward; the character is linked again."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO character_scans (lodestone_id, fflogs_id, scanned_utc, newest_report_start) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (lodestone_id) DO UPDATE SET "
                "fflogs_id = COALESCE(EXCLUDED.fflogs_id, character_scans.fflogs_id), scanned_utc = EXCLUDED.scanned_utc, "
                "newest_report_start = GREATEST(EXCLUDED.newest_report_start, character_scans.newest_report_start), "
                "unlinked_utc = NULL", (lodestone_id, fflogs_id, iso(now), newest_report_start))

    def mark_unlinked_if_orphaned(self, lodestone_id, now):
        """No player has this character any more: start its cache clock. Returns True when it was marked."""
        if self.conn.execute("SELECT 1 FROM characters WHERE lodestone_id = ?", (lodestone_id,)).fetchone():
            return False
        if not (self.character_scan(lodestone_id) or self.progress_of(lodestone_id)):
            return False
        with self.conn:
            self.conn.execute(
                "INSERT INTO character_scans (lodestone_id, scanned_utc, unlinked_utc) VALUES (?, ?, ?) "
                "ON CONFLICT (lodestone_id) DO UPDATE SET unlinked_utc = EXCLUDED.unlinked_utc",
                (lodestone_id, iso(now), iso(now)))
        return True

    def relink_scan(self, lodestone_id):
        """The character is linked again. Returns False when no real scan is cached for it (none, or only the row
        an unlink of party-end progress created, or a character FFLogs did not know)."""
        scan = self.character_scan(lodestone_id)
        if scan is None or scan["fflogs_id"] is None:
            return False
        with self.conn:
            self.conn.execute("UPDATE character_scans SET unlinked_utc = NULL WHERE lodestone_id = ?", (lodestone_id,))
        return True

    def purge_unlinked_progress(self, cutoff):
        """Forget characters unlinked before `cutoff`. Returns how many characters were forgotten."""
        gone = [r["lodestone_id"] for r in self.conn.execute(
            "SELECT lodestone_id FROM character_scans WHERE unlinked_utc IS NOT NULL AND unlinked_utc < ? "
            "AND NOT EXISTS (SELECT 1 FROM characters c WHERE c.lodestone_id = character_scans.lodestone_id)",
            (iso(cutoff),)).fetchall()]
        with self.conn:
            for lid in gone:
                self.conn.execute("DELETE FROM character_progress WHERE lodestone_id = ?", (lid,))
                self.conn.execute("DELETE FROM character_scans WHERE lodestone_id = ?", (lid,))
                self.conn.execute("DELETE FROM fflogs_pulls WHERE lodestone_id = ?", (lid,))
        return len(gone)

    def characters_missing_progress(self, fight_id):
        """Linked characters with no prog map row for this fight and no scan already waiting."""
        return self.conn.execute(
            "SELECT c.* FROM characters c WHERE NOT EXISTS (SELECT 1 FROM character_progress p "
            "WHERE p.lodestone_id = c.lodestone_id AND p.fight_id = ?) AND NOT EXISTS (SELECT 1 FROM prog_jobs j "
            "WHERE j.character_id = c.id AND j.reason IN ('register', 'refresh') AND j.status = 'queued') ORDER BY c.id",
            (fight_id,)).fetchall()

    def characters_due_refresh(self, cutoff):
        """Linked characters not scanned since `cutoff` (or never), with no lookup already waiting."""
        return self.conn.execute(
            "SELECT c.* FROM characters c LEFT JOIN character_scans s ON s.lodestone_id = c.lodestone_id "
            "WHERE (s.scanned_utc IS NULL OR s.scanned_utc < ?) AND NOT EXISTS (SELECT 1 FROM prog_jobs j "
            "WHERE j.character_id = c.id AND j.reason IN ('register', 'refresh') AND j.status = 'queued') ORDER BY c.id",
            (iso(cutoff),)).fetchall()

    # ------------------------------------------------------------ service status (FFLogs)

    def service_status(self, name):
        return self.conn.execute("SELECT * FROM service_status WHERE name = ?", (name,)).fetchone()

    def record_service(self, name, ok, now, error=None):
        """Note one call to an outside service. Returns True when this call ended a run of failures."""
        before = self.service_status(name)
        was_down = bool(before and before["fail_since_utc"])
        with self.conn:
            self.conn.execute("INSERT INTO service_status (name) VALUES (?) ON CONFLICT DO NOTHING", (name,))
            if ok:
                self.conn.execute("UPDATE service_status SET ok_utc = ?, fail_since_utc = NULL WHERE name = ?",
                                  (iso(now), name))
            else:
                self.conn.execute(
                    "UPDATE service_status SET last_fail_utc = ?, last_error = ?, "
                    "fail_since_utc = COALESCE(fail_since_utc, ?) WHERE name = ?",
                    (iso(now), (error or "")[:300], iso(now), name))
        return bool(ok and was_down)

    def mark_service_alerted(self, name, now):
        with self.conn:
            self.conn.execute("UPDATE service_status SET alerted_utc = ? WHERE name = ?", (iso(now) if now else None, name))

    def reached_counts(self, party_id):
        """(said yes, said no) to "did the party reach its target?"."""
        rows = self.conn.execute("SELECT reached_target FROM party_wrapups WHERE party_id = ? AND reached_target IS NOT NULL",
                                 (party_id,)).fetchall()
        return sum(1 for r in rows if r["reached_target"]), sum(1 for r in rows if not r["reached_target"])

    def holdbacks_by(self, party_id, reporter_id):
        return self.conn.execute("SELECT * FROM party_holdbacks WHERE party_id = ? AND reporter_id = ? ORDER BY id",
                                 (party_id, str(reporter_id))).fetchall()

    def wrapup(self, party_id, reporter_id):
        return self.conn.execute("SELECT * FROM party_wrapups WHERE party_id = ? AND reporter_id = ?",
                                 (party_id, str(reporter_id))).fetchone()

    def holdback_rows(self, as_of, since=None, include_dismissed=False):
        """Reports created in (since, as_of] with the slot and party number, oldest first."""
        rows = self.conn.execute(
            """SELECT h.*, s.slot_key, s.start_utc, p.party_index, r.fight_id FROM party_holdbacks h
               JOIN slots s ON s.id = h.slot_id JOIN runs r ON r.id = h.run_id LEFT JOIN parties p ON p.id = h.party_id
               WHERE h.created_utc <= ? ORDER BY h.created_utc, h.id""", (iso(as_of),)).fetchall()
        return [r for r in rows if (since is None or r["created_utc"] >= iso(since))
                and (include_dismissed or r["dismissed_utc"] is None)]

    def parties_ended_after(self, discord_id, fight_id, after_utc, until_utc):
        """Ids of parties of this fight the player was in that ended after `after_utc` and by `until_utc` (their later,
        "clean" parties, as known then)."""
        rows = self.conn.execute(
            """SELECT p.id FROM party_members m JOIN parties p ON p.id = m.party_id JOIN runs r ON r.id = p.run_id
               WHERE m.discord_id = ? AND r.fight_id = ? AND p.ended_utc IS NOT NULL AND p.ended_utc > ?
                 AND p.ended_utc <= ? AND r.is_test = 0""",
            (str(discord_id), fight_id, after_utc, until_utc)).fetchall()
        return [r["id"] for r in rows]

    def dismiss_holdback(self, holdback_id, by, now, note=""):
        with self.conn:
            self.conn.execute("UPDATE party_holdbacks SET dismissed_by = ?, dismissed_utc = ?, dismissed_note = ? "
                              "WHERE id = ?", (str(by), iso(now), note or None, holdback_id))

    def restore_holdback(self, holdback_id):
        with self.conn:
            self.conn.execute("UPDATE party_holdbacks SET dismissed_by = NULL, dismissed_utc = NULL, "
                              "dismissed_note = NULL WHERE id = ?", (holdback_id,))

    def move_slot_start(self, slot_id, start_utc):
        """Debug only: move a slot's start (used by /debug complete to make a slot count as ended)."""
        with self.conn:
            self.conn.execute("UPDATE slots SET start_utc = ? WHERE id = ?", (iso(start_utc), slot_id))

    def parties_awaiting_rating(self):
        """Approved parties in a thread (their own or their slot's) without a "Rate" button yet, with their slot's
        timing and the run's server (the caller checks the end and the window)."""
        return self.conn.execute(
            """SELECT p.*, s.slot_key, s.start_utc, s.minutes, s.actual_minutes, s.thread_id AS slot_thread_id,
                      r.guild_id
               FROM parties p JOIN slots s ON s.id = p.slot_id JOIN runs r ON r.id = p.run_id
               WHERE p.status IN ('confirmed', 'done') AND p.rating_posted_utc IS NULL AND r.is_test = 0
                 AND (p.thread_id IS NOT NULL OR s.thread_id IS NOT NULL)
               ORDER BY s.start_utc, p.party_index""").fetchall()

    def party(self, party_id):
        """A party row joined with its slot (start, minutes, actual_minutes, key)."""
        return self.conn.execute(
            """SELECT p.*, s.slot_key, s.start_utc, s.minutes, s.actual_minutes, s.thread_id AS slot_thread_id,
                      COALESCE(p.thread_deleted_utc, CASE WHEN p.thread_id IS NULL THEN s.thread_deleted_utc END) AS thread_gone_utc
               FROM parties p JOIN slots s ON s.id = p.slot_id WHERE p.id = ?""", (party_id,)).fetchone()

    def member_parties(self, discord_id):
        """Every approved party the player is in, newest first (all runs), joined with its slot."""
        return self.conn.execute(
            """SELECT p.id AS party_id, p.run_id, p.party_index, p.status, s.id AS slot_id, s.slot_key,
                      s.start_utc, s.minutes, s.actual_minutes, p.ended_utc, p.started_utc,
                      COALESCE(p.thread_deleted_utc, CASE WHEN p.thread_id IS NULL THEN s.thread_deleted_utc END) AS thread_gone_utc
               FROM party_members m JOIN parties p ON p.id = m.party_id JOIN slots s ON s.id = p.slot_id
               JOIN runs r ON r.id = p.run_id
               WHERE m.discord_id = ? AND p.status IN ('confirmed', 'done') AND r.is_test = 0
               ORDER BY s.start_utc DESC, p.id""",
            (str(discord_id),)).fetchall()

    # ------------------------------------------------------------ party ended, edits, standby

    def log_change(self, party, actor_id, kind, now, *, player_id=None, other_player_id=None, reason_code=None,
                   reason_text=None, warnings=None, detail=None):
        """Append one row to party_changes (call inside `with self.conn`). Returns its id."""
        return self.conn.execute(
            """INSERT INTO party_changes (party_id, run_id, slot_id, at_utc, actor_id, kind, player_id,
                                          other_player_id, reason_code, reason_text, warnings_json, detail_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (party["id"], party["run_id"], party["slot_id"], iso(now), str(actor_id), kind,
             None if player_id is None else str(player_id), None if other_player_id is None else str(other_player_id),
             reason_code, reason_text, json.dumps(warnings) if warnings else None,
             json.dumps(detail) if detail else None)).fetchone()["id"]

    def party_changes(self, party_id):
        return self.conn.execute("SELECT * FROM party_changes WHERE party_id = ? ORDER BY id", (party_id,)).fetchall()

    def change(self, change_id):
        return self.conn.execute("SELECT * FROM party_changes WHERE id = ?", (change_id,)).fetchone()

    def party_original(self, party_id):
        row = self.conn.execute("SELECT * FROM party_originals WHERE party_id = ?", (party_id,)).fetchone()
        return None if row is None else {"target_idx": row["target_idx"], "members": json.loads(row["members_json"])}

    def end_party(self, party_id, now, by, minutes, actor_id=None, override=False, scheduled_end=None):
        """Mark a party done and log `minutes` of play for each member. `by` is a discord id or 'auto'.

        Returns False when it was already ended. `minutes` is the time played (see parties.minutes_played).
        """
        party = self.party(party_id)
        if party is None or party["ended_utc"] or party["status"] not in ("confirmed", "done"):
            return False
        with self.conn:
            won = self.conn.execute(                    # only one ender wins, even against another process
                "UPDATE parties SET status = 'done', ended_utc = ?, ended_by = ?, scheduled_end_utc = ? "
                "WHERE id = ? AND ended_utc IS NULL RETURNING id",
                (iso(now), str(by), iso(scheduled_end) if scheduled_end else None, party_id)).fetchone()
            if won is None:
                return False
            self.conn.executemany(
                "INSERT INTO play_log (slot_id, discord_id, minutes) VALUES (?, ?, ?) "
                "ON CONFLICT (slot_id, discord_id) DO UPDATE SET minutes = excluded.minutes",
                [(party["slot_id"], m["discord_id"], minutes) for m in self.party_members(party_id)])
            if by != "auto":
                self.log_change(party, actor_id or by, "end_override" if override else "ended", now,
                                detail={"minutes": minutes})
        return True

    def undo_end_party(self, party_id, now, actor_id):
        """Reopen an ended party: back to confirmed, its members' play_log rows removed, rating button reset."""
        party = self.party(party_id)
        if party is None or not party["ended_utc"]:
            return False
        with self.conn:
            self.conn.execute(
                "UPDATE parties SET status = 'confirmed', ended_utc = NULL, ended_by = NULL, rating_posted_utc = NULL, "
                "finished_utc = NULL, scheduled_end_utc = NULL WHERE id = ?", (party_id,))
            self.conn.execute(                                   # its FFLogs lookups start over at the next end
                "UPDATE prog_jobs SET status = 'failed', finished_utc = ?, last_error = 'party reopened' "
                "WHERE party_id = ? AND status = 'queued'", (iso(now), party_id))
            self.conn.execute("DELETE FROM party_fflogs WHERE party_id = ?", (party_id,))
            self.conn.execute("DELETE FROM party_fflogs_reports WHERE party_id = ?", (party_id,))
            self.conn.execute("DELETE FROM party_fflogs_maybe WHERE party_id = ?", (party_id,))
            self.conn.execute("DELETE FROM party_fflogs_members WHERE party_id = ?", (party_id,))
            self.conn.execute("UPDATE party_pf SET in_log = NULL WHERE party_id = ?", (party_id,))
            self.conn.execute(
                "DELETE FROM play_log WHERE slot_id = ? AND discord_id IN "
                "(SELECT discord_id FROM party_members WHERE party_id = ?)", (party["slot_id"], party_id))
            self.log_change(party, actor_id, "end_undo", now)
        return True

    def claim_party_rating(self, party_id, now):
        """Mark the rate prompt as posted before posting it: False when another path (button or minute loop)
        already claimed it, so a party never gets two prompts. Release it if the post fails."""
        with self.conn:
            return self.conn.execute("UPDATE parties SET rating_posted_utc = ? WHERE id = ? AND rating_posted_utc "
                                     "IS NULL", (iso(now), party_id)).rowcount == 1

    def release_party_rating(self, party_id):
        with self.conn:
            self.conn.execute("UPDATE parties SET rating_posted_utc = NULL WHERE id = ?", (party_id,))

    def mark_party_rating_posted(self, party_id, now):
        with self.conn:
            self.conn.execute("UPDATE parties SET rating_posted_utc = ? WHERE id = ?", (iso(now), party_id))

    def parties_to_auto_end(self):
        """Confirmed parties with their slot's timing; the caller checks whether the slot has run out."""
        return self.conn.execute(
            """SELECT p.id, p.started_utc, s.start_utc, s.minutes, s.actual_minutes, r.guild_id FROM parties p
               JOIN slots s ON s.id = p.slot_id JOIN runs r ON r.id = p.run_id
               WHERE p.status = 'confirmed' AND r.is_test = 0 ORDER BY s.start_utc, p.id""").fetchall()

    def set_party_started(self, party_id, now):
        """'We started': once. Returns False when it was already set."""
        with self.conn:
            return self.conn.execute("UPDATE parties SET started_utc = ? WHERE id = ? AND started_utc IS NULL",
                                     (iso(now), party_id)).rowcount == 1

    def set_party_finished(self, party_id, now, minutes):
        """'Ended now': once, after an automatic end; the members' play time becomes `minutes`."""
        party = self.party(party_id)
        with self.conn:
            if self.conn.execute("UPDATE parties SET finished_utc = ? WHERE id = ? AND finished_utc IS NULL",
                                 (iso(now), party_id)).rowcount != 1:
                return False
            self.conn.executemany(
                "UPDATE play_log SET minutes = ? WHERE slot_id = ? AND discord_id = ?",
                [(minutes, party["slot_id"], m["discord_id"]) for m in self.party_members(party_id)])
        return True

    def widen_party_jobs(self, party_id, start, end, due):
        """Queued FFLogs lookups of a party search this window instead, and run no earlier than `due` (logs need time
        to be uploaded after the real end). Returns how many were changed."""
        with self.conn:
            return self.conn.execute(
                "UPDATE prog_jobs SET window_start_utc = ?, window_end_utc = ?, "
                "due_utc = CASE WHEN due_utc < ? THEN ? ELSE due_utc END WHERE party_id = ? AND status = 'queued'",
                (iso(start), iso(end), iso(due), iso(due), party_id)).rowcount

    def parties_sharing_members(self, party_id, since, until):
        """Other approved parties (joined with their slot) with a player in common, whose slot starts in [since, until]."""
        return self.conn.execute(
            """SELECT DISTINCT p.*, s.start_utc, s.minutes, s.actual_minutes FROM parties p
               JOIN slots s ON s.id = p.slot_id JOIN party_members m ON m.party_id = p.id
               WHERE p.id <> ? AND p.status IN ('confirmed', 'done') AND s.start_utc BETWEEN ? AND ?
                 AND m.discord_id IN (SELECT discord_id FROM party_members WHERE party_id = ?)""",
            (party_id, iso(since), iso(until), party_id)).fetchall()

    def standby_pool(self, slot_id):
        """Players who could fill in for a slot: ticked it (or were put back on standby) and sit in no approved party then."""
        rows = self.conn.execute(
            """SELECT discord_id FROM availability WHERE slot_id = ?
               UNION SELECT discord_id FROM standby WHERE slot_id = ?""", (slot_id, slot_id)).fetchall()
        seated = {r[0] for r in self.conn.execute(
            """SELECT m.discord_id FROM party_members m JOIN parties p ON p.id = m.party_id
               WHERE p.slot_id = ? AND p.status IN ('confirmed', 'done')""", (slot_id,))}
        return sorted(r[0] for r in rows if r[0] not in seated)

    def party_pf(self, party_id):
        """Seats of this party filled from Party Finder: rows with id, role, name."""
        return self.conn.execute("SELECT * FROM party_pf WHERE party_id = ? ORDER BY id", (party_id,)).fetchall()

    def set_pf_character(self, pf_id, name, world, lodestone_id, by, now):
        """The character who sat in a Party Finder seat (checked on the Lodestone by the caller)."""
        with self.conn:
            self.conn.execute("UPDATE party_pf SET char_name = ?, char_world = ?, lodestone_id = ?, char_by = ?, "
                              "char_utc = ?, in_log = NULL WHERE id = ?", (name, world, lodestone_id and str(lodestone_id), str(by),
                                                            iso(now), pf_id))

    def add_party_fflogs_reports(self, party_id, codes):
        """Reports accepted as the party's (the search's, or one given by hand)."""
        with self.conn:
            self.conn.executemany("INSERT INTO party_fflogs_reports (party_id, code) VALUES (?, ?) ON CONFLICT DO NOTHING",
                                  [(party_id, c) for c in codes])

    def party_fflogs_reports(self, party_id):
        return {r["code"] for r in self.conn.execute("SELECT code FROM party_fflogs_reports WHERE party_id = ?",
                                                     (party_id,)).fetchall()}

    def set_party_fflogs_maybe(self, party_id, code, players):
        """A log to ask about: maybe the party's, with too few known players in it. `players`: [[name, world], ...]."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO party_fflogs_maybe (party_id, code, players) VALUES (?, ?, ?) ON CONFLICT (party_id) "
                "DO UPDATE SET code = EXCLUDED.code, players = EXCLUDED.players, answer = NULL, answered_by = NULL, "
                "answered_utc = NULL", (party_id, code, json.dumps(players)))

    def party_fflogs_maybe(self, party_id):
        return self.conn.execute("SELECT * FROM party_fflogs_maybe WHERE party_id = ?", (party_id,)).fetchone()

    def answer_party_fflogs_maybe(self, party_id, answer, by, now):
        """'yes' / 'no': is the log the party's? False when it was answered already (the first press counts)."""
        with self.conn:
            return self.conn.execute(
                "UPDATE party_fflogs_maybe SET answer = ?, answered_by = ?, answered_utc = ? "
                "WHERE party_id = ? AND answer IS NULL", (answer, str(by), iso(now), party_id)).rowcount == 1

    def drop_open_fflogs_maybe(self, party_id):
        """Stop asking (another log was given, or a new search found the party's)."""
        with self.conn:
            self.conn.execute("DELETE FROM party_fflogs_maybe WHERE party_id = ? AND answer IS NULL", (party_id,))

    def set_pf_in_log(self, party_id, found):
        """{party_pf id: whether its character was in the party's log}."""
        with self.conn:
            self.conn.executemany("UPDATE party_pf SET in_log = ? WHERE id = ? AND party_id = ?",
                                  [(int(bool(v)), pf_id, party_id) for pf_id, v in found.items()])

    # ------------------------------------------------------------ FFLogs tests (/fflogs test)

    def test_run(self, guild_id, fight_id):
        return self.conn.execute("SELECT * FROM runs WHERE guild_id = ? AND fight_id = ? AND is_test = 1",
                                 (str(guild_id), fight_id)).fetchone()

    def create_test_run(self, guild_id, fight_id, now):
        """The server's hidden test event for a fight (made once; a party's fight is its event's); returns its id."""
        run = self.test_run(guild_id, fight_id)
        if run:
            return run["id"]
        fight = self.fight(fight_id)
        name = f"🧪 FFLogs tests ({fight['short_name'] or fight['name']})"
        day = now.date().isoformat()
        with self.conn:
            return self.conn.execute(
                """INSERT INTO runs (guild_id, name, fight_id, start_date, end_date, signup_deadline_utc, status,
                                     created_by, created_utc, is_test)
                   VALUES (?, ?, ?, ?, ?, ?, 'closed', 'bot', ?, 1) RETURNING id""",
                (str(guild_id), name, fight_id, day, day, iso(now), iso(now))).fetchone()["id"]

    def add_test_slot(self, run_id, start, minutes):
        """A slot of the test event starting at `start`. Its key is the New York minute; a taken one moves on a
        minute (two testers starting together), the real start stays."""
        from zoneinfo import ZoneInfo
        local = start.astimezone(ZoneInfo("America/New_York")).replace(second=0, microsecond=0)
        with self.conn:
            while True:
                key = local.strftime("%Y-%m-%dT%H:%M")
                row = self.conn.execute(
                    "INSERT INTO slots (run_id, slot_key, start_utc, minutes) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT DO NOTHING RETURNING id", (run_id, key, iso(start), minutes)).fetchone()
                if row:
                    return row["id"]
                local += timedelta(minutes=1)

    def add_pf_seat(self, party_id, role, by, now):
        """A Party Finder seat with no label (the FFLogs test's PF players); returns its id."""
        with self.conn:
            return self.conn.execute("INSERT INTO party_pf (party_id, role, name, added_utc, added_by) "
                                     "VALUES (?, ?, NULL, ?, ?) RETURNING id", (party_id, role, iso(now), str(by))
                                     ).fetchone()["id"]

    def end_test_party(self, party_id, now, by):
        """A test party is over: done, without play time (a test is not an event)."""
        with self.conn:
            return self.conn.execute("UPDATE parties SET status = 'done', ended_utc = ?, ended_by = ? "
                                     "WHERE id = ? AND ended_utc IS NULL", (iso(now), str(by), party_id)).rowcount == 1

    def add_fflogs_test(self, party_id, guild_id, channel_id, tester_id, scenario, now, given_code=None):
        """`given_code`: the log its tester linked for an already played party."""
        with self.conn:
            self.conn.execute("INSERT INTO fflogs_tests (party_id, guild_id, channel_id, tester_id, scenario, created_utc, "
                              "given_code) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (party_id, str(guild_id), str(channel_id), str(tester_id), scenario, iso(now), given_code))

    def fflogs_test(self, party_id):
        return self.conn.execute("SELECT * FROM fflogs_tests WHERE party_id = ?", (party_id,)).fetchone()

    def open_fflogs_test(self, tester_id):
        return self.conn.execute("SELECT * FROM fflogs_tests WHERE tester_id = ? AND ended_utc IS NULL",
                                 (str(tester_id),)).fetchone()

    def running_tests_with(self, discord_ids):
        """Running /fflogs tests with any of these players in them: rows of discord_id, tester_id."""
        ids = [str(d) for d in discord_ids]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        return self.conn.execute(
            f"""SELECT m.discord_id, t.tester_id FROM fflogs_tests t JOIN party_members m ON m.party_id = t.party_id
                WHERE t.ended_utc IS NULL AND m.discord_id IN ({marks}) ORDER BY t.created_utc, m.discord_id""",
            ids).fetchall()

    def end_fflogs_test(self, party_id, now):
        with self.conn:
            return self.conn.execute("UPDATE fflogs_tests SET ended_utc = ? WHERE party_id = ? AND ended_utc IS NULL",
                                     (iso(now), party_id)).rowcount == 1

    def delete_running_test(self, party_id):
        """Throw away a /fflogs test still running: its party (the test row, members, PF seats and any queued search
        go with it) and its slot. False when there is no running test for the party."""
        with self.conn:
            row = self.conn.execute(
                "SELECT p.slot_id FROM fflogs_tests t JOIN parties p ON p.id = t.party_id "
                "WHERE t.party_id = ? AND t.ended_utc IS NULL", (party_id,)).fetchone()
            if row is None:
                return False
            self.conn.execute("DELETE FROM parties WHERE id = ?", (party_id,))
            self.conn.execute("DELETE FROM slots WHERE id = ? AND NOT EXISTS (SELECT 1 FROM parties WHERE slot_id = ?)",
                              (row["slot_id"], row["slot_id"]))
            return True

    def fflogs_tests_to_end(self, before):
        """Tests still running that started before `before`."""
        return self.conn.execute("SELECT * FROM fflogs_tests WHERE ended_utc IS NULL AND created_utc < ? "
                                 "ORDER BY party_id", (iso(before),)).fetchall()

    def create_manual_party(self, slot_id, actor_id, now, target_idx):
        """An empty approved party in a slot, built by hand. Takes the next free party number of the slot (drafts
        count, so confirming a draft later cannot collide). Returns the party id."""
        slot = self.conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        with self.conn:
            index = self.conn.execute("SELECT COALESCE(MAX(party_index), -1) + 1 FROM parties WHERE slot_id = ?",
                                      (slot_id,)).fetchone()[0]
            pid = self.conn.execute(
                "INSERT INTO parties (run_id, slot_id, party_index, status, target_idx) "
                "VALUES (?, ?, ?, 'confirmed', ?) RETURNING id", (slot["run_id"], slot_id, index, target_idx)).fetchone()["id"]
            self.log_change(self.party(pid), actor_id, "create", now, detail={"target_idx": target_idx})
        return pid

    def set_party_help(self, party_id, by, note, now):
        """Flag a party as asking for help (re-asking replaces the note)."""
        with self.conn:
            self.conn.execute("UPDATE parties SET help_requested_utc = ?, help_by = ?, help_note = ? WHERE id = ?",
                              (iso(now), str(by), note or None, party_id))

    def clear_party_help(self, party_id):
        with self.conn:
            self.conn.execute("UPDATE parties SET help_requested_utc = NULL, help_by = NULL, help_note = NULL "
                              "WHERE id = ?", (party_id,))

    def delete_party(self, party_id):
        """Delete an approved party with everything hanging off it (members, seats, prompts). The change log keeps its
        rows (party_id becomes NULL) so notices already sent still show their reason."""
        party = self.party(party_id)
        if party is None or party["status"] not in ("confirmed", "done"):
            return False
        with self.conn:
            self.conn.execute("DELETE FROM parties WHERE id = ?", (party_id,))
        return True

    def add_party_members(self, party_id, members):
        """Testing (/debug parties): seat [(discord_id, role)] in a party directly, no checks."""
        with self.conn:
            self.conn.executemany(
                "INSERT INTO party_members (party_id, discord_id, role, is_helper, placed_down, distance) "
                "VALUES (?, ?, ?, 0, 0, 0)", [(party_id, str(d), r) for d, r in members])

    def day_parties(self, run_id, day):
        """Every party of a run's day, drafts included, with its slot's thread."""
        return self.conn.execute(
            """SELECT p.*, s.slot_key, s.thread_id AS slot_thread_id FROM parties p JOIN slots s ON s.id = p.slot_id
               WHERE p.run_id = ? AND substr(s.slot_key, 1, 10) = ? ORDER BY s.start_utc, p.party_index""",
            (run_id, day)).fetchall()

    def clear_day_parties(self, run_id, day):
        """Testing (/debug clear_day): delete every party of the day with its confirmations and confirmation
        messages, and forget the slots' threads, so the day can be drafted again. Returns the parties deleted."""
        slots = [s["id"] for s in self.slots_on(run_id, day)]
        with self.conn:
            n = self.conn.execute("DELETE FROM parties WHERE run_id = ? AND slot_id = ANY(?)", (run_id, slots)).rowcount
            self.conn.execute("DELETE FROM confirmations WHERE slot_id = ANY(?)", (slots,))
            self.conn.execute("DELETE FROM confirm_prompts WHERE slot_id = ANY(?)", (slots,))
            self.conn.execute("UPDATE slots SET thread_id = NULL, rating_posted_utc = NULL WHERE id = ANY(?)", (slots,))
        return n

    def delete_empty_party(self, party_id):
        """Remove an approved party nobody sits in. Returns False when it has players, Party Finder seats or ended."""
        party = self.party(party_id)
        if party is None or party["status"] != "confirmed":
            return False
        with self.conn:
            if self.party_members(party_id) or self.party_pf(party_id):
                return False
            self.conn.execute("DELETE FROM parties WHERE id = ?", (party_id,))
        return True

    def active_slot_parties(self, slot_id):
        """The approved parties (confirmed or done) of a slot, in party order."""
        return self.conn.execute(
            "SELECT * FROM parties WHERE slot_id = ? AND status IN ('confirmed', 'done') ORDER BY party_index",
            (slot_id,)).fetchall()

    def apply_slot_edit(self, slot_id, after, changes, actor_id, now):
        """Apply a whole composition edit of one slot in one transaction.

        `after` maps party_id to {"members": {discord_id: {"role", "is_helper"}}, "pf": [{"id" or None, "role",
        "name"}]}: the state wanted for every party that changes. Members who leave a party lose the ratings and
        feedback they gave or got there (they were not there); those who leave the slot altogether go to standby and
        lose their play_log row and slot votes; those who join the slot leave standby and, if the party already
        ended, get the same minutes as its other members. `changes` are party_changes rows to log (dicts with
        party_id, kind and the log_change fields). Returns the ids of the logged changes, in order.
        """
        def seated():
            return {r[0] for r in self.conn.execute(
                """SELECT m.discord_id FROM party_members m JOIN parties p ON p.id = m.party_id
                   WHERE p.slot_id = ? AND p.status IN ('confirmed', 'done')""", (slot_id,))}

        ids = []
        with self.conn:
            before_seated = seated()
            minutes = {}
            for pid in after:
                minutes[pid] = self.conn.execute(
                    "SELECT MAX(minutes) FROM play_log WHERE slot_id = ? AND discord_id IN "
                    "(SELECT discord_id FROM party_members WHERE party_id = ?)", (slot_id, pid)).fetchone()[0]
            for pid, want in after.items():
                have = {m["discord_id"]: m for m in self.party_members(pid)}
                for did in have:
                    if did not in want["members"]:
                        self.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = ?", (pid, did))
                        self.conn.execute("DELETE FROM party_ratings WHERE party_id = ? AND voter_id = ?", (pid, did))
                        self.conn.execute("DELETE FROM party_feedback WHERE party_id = ? AND (reporter_id = ? OR target_id = ?)",
                                          (pid, did, did))
                for did, m in want["members"].items():
                    if did not in have:
                        self.conn.execute(
                            "INSERT INTO party_members (party_id, discord_id, role, is_helper, placed_down, distance) "
                            "VALUES (?, ?, ?, ?, 0, 0)", (pid, did, m["role"], int(m.get("is_helper", False))))
                    elif have[did]["role"] != m["role"]:
                        self.conn.execute("UPDATE party_members SET role = ? WHERE party_id = ? AND discord_id = ?",
                                          (m["role"], pid, did))
                keep = {x["id"] for x in want["pf"] if x.get("id")}
                for row in self.party_pf(pid):
                    if row["id"] not in keep:
                        self.conn.execute("DELETE FROM party_pf WHERE id = ?", (row["id"],))
                for x in want["pf"]:
                    if x.get("id"):
                        self.conn.execute("UPDATE party_pf SET role = ?, name = ? WHERE id = ?",
                                          (x["role"], x.get("name"), x["id"]))
                    else:
                        self.conn.execute("INSERT INTO party_pf (party_id, role, name, added_utc, added_by) "
                                          "VALUES (?, ?, ?, ?, ?)", (pid, x["role"], x.get("name"), iso(now), str(actor_id)))
            after_seated = seated()
            for did in before_seated - after_seated:                      # left the slot
                self.conn.execute("INSERT INTO standby (slot_id, discord_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                                  (slot_id, did))
                self.conn.execute("DELETE FROM play_log WHERE slot_id = ? AND discord_id = ?", (slot_id, did))
                self.conn.execute("DELETE FROM votes WHERE slot_id = ? AND (voter_id = ? OR target_id = ?)",
                                  (slot_id, did, did))
            for did in after_seated - before_seated:                      # joined the slot
                self.conn.execute("DELETE FROM standby WHERE slot_id = ? AND discord_id = ?", (slot_id, did))
                for pid, want in after.items():
                    party = self.party(pid)
                    if did in want["members"] and party["ended_utc"] and minutes.get(pid) is not None:
                        self.conn.execute("INSERT INTO play_log (slot_id, discord_id, minutes) VALUES (?, ?, ?) "
                                          "ON CONFLICT (slot_id, discord_id) DO UPDATE SET minutes = excluded.minutes",
                                          (slot_id, did, minutes[pid]))
            for c in changes:
                party = self.party(c["party_id"])
                ids.append(self.log_change(
                    party, actor_id, c["kind"], now, player_id=c.get("player_id"),
                    other_player_id=c.get("other_player_id"), reason_code=c.get("reason_code"),
                    reason_text=c.get("reason_text"), warnings=c.get("warnings"), detail=c.get("detail")))
        return ids

    def swap_member(self, party_id, out_id, in_id, in_role, actor_id, now, *, reason_code, reason_text,
                    warnings=None, is_helper=False, source="panel"):
        """Replace one member of an approved party. Returns the party_changes id.

        The player taken out goes back to standby, loses their play_log row (and any rating they gave or got
        for that slot, since they were not there); the player put in leaves standby and, if the party already
        ended, gets the same minutes as the others.
        """
        party = self.party(party_id)
        members = {m["discord_id"]: m for m in self.party_members(party_id)}
        out_id, in_id = str(out_id), str(in_id)
        if party is None or out_id not in members or in_id in members:
            raise ValueError("swap does not apply to this party")
        with self.conn:
            minutes = self.conn.execute(
                "SELECT MAX(minutes) FROM play_log WHERE slot_id = ? AND discord_id IN "
                "(SELECT discord_id FROM party_members WHERE party_id = ?)", (party["slot_id"], party_id)).fetchone()[0]
            self.conn.execute("DELETE FROM party_members WHERE party_id = ? AND discord_id = ?", (party_id, out_id))
            self.conn.execute(
                "INSERT INTO party_members (party_id, discord_id, role, is_helper, placed_down, distance) "
                "VALUES (?, ?, ?, ?, 0, 0)", (party_id, in_id, in_role, int(is_helper)))
            self.conn.execute("DELETE FROM standby WHERE slot_id = ? AND discord_id = ?", (party["slot_id"], in_id))
            self.conn.execute("INSERT INTO standby (slot_id, discord_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                              (party["slot_id"], out_id))
            self.conn.execute("DELETE FROM play_log WHERE slot_id = ? AND discord_id = ?", (party["slot_id"], out_id))
            self.conn.execute("DELETE FROM votes WHERE slot_id = ? AND (voter_id = ? OR target_id = ?)",
                              (party["slot_id"], out_id, out_id))
            self.conn.execute("DELETE FROM party_ratings WHERE party_id = ? AND voter_id = ?", (party_id, out_id))
            self.conn.execute("DELETE FROM party_feedback WHERE party_id = ? AND (reporter_id = ? OR target_id = ?)",
                              (party_id, out_id, out_id))
            if party["ended_utc"] and minutes is not None:
                self.conn.execute("INSERT INTO play_log (slot_id, discord_id, minutes) VALUES (?, ?, ?) "
                                  "ON CONFLICT (slot_id, discord_id) DO UPDATE SET minutes = excluded.minutes",
                                  (party["slot_id"], in_id, minutes))
            return self.log_change(party, actor_id, "swap", now, player_id=out_id, other_player_id=in_id,
                                   reason_code=reason_code, reason_text=reason_text, warnings=warnings,
                                   detail={"out_role": members[out_id]["role"], "in_role": in_role, "source": source})

    def set_member_role(self, party_id, discord_id, role, actor_id, now, *, reason_code="other", reason_text="",
                        warnings=None, source="panel"):
        party = self.party(party_id)
        old = {m["discord_id"]: m["role"] for m in self.party_members(party_id)}.get(str(discord_id))
        if party is None or old is None:
            raise ValueError("that player is not in the party")
        with self.conn:
            self.conn.execute("UPDATE party_members SET role = ? WHERE party_id = ? AND discord_id = ?",
                              (role, party_id, str(discord_id)))
            return self.log_change(party, actor_id, "role", now, player_id=discord_id, reason_code=reason_code,
                                   reason_text=reason_text, warnings=warnings,
                                   detail={"old_role": old, "new_role": role, "source": source})

    # ------------------------------------------------------------ votes (append-only)

    def add_vote(self, run_id, slot_id, voter_id, target_id, vote, now):
        with self.conn:
            self.conn.execute(
                "INSERT INTO votes (run_id, slot_id, voter_id, target_id, vote, created_utc) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, slot_id, str(voter_id), str(target_id), vote, iso(now)))

    def latest_votes(self, as_of, since=None):
        """The current vote of every (voter, target) pair as of `as_of`: the latest row created at or before
        it (ties broken by id), neutral included. `since` drops pairs whose latest vote is older than it."""
        rows = self.conn.execute(
            """SELECT v.* FROM votes v
               WHERE v.created_utc <= ? AND v.id = (
                   SELECT v2.id FROM votes v2 WHERE v2.voter_id = v.voter_id AND v2.target_id = v.target_id
                     AND v2.created_utc <= ? ORDER BY v2.created_utc DESC, v2.id DESC LIMIT 1)
               ORDER BY v.voter_id, v.target_id""", (iso(as_of), iso(as_of))).fetchall()
        return [r for r in rows if since is None or r["created_utc"] >= iso(since)]

    def latest_vote(self, voter_id, target_id, as_of):
        row = self.conn.execute(
            """SELECT vote FROM votes WHERE voter_id = ? AND target_id = ? AND created_utc <= ?
               ORDER BY created_utc DESC, id DESC LIMIT 1""", (str(voter_id), str(target_id), iso(as_of))).fetchone()
        return row["vote"] if row else None
