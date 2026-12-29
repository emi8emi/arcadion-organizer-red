"""Shared fixtures: a bot context on a private Postgres schema, a fixed clock, and fake Discord interactions.

The tests need a PostgreSQL server (`docker compose up -d` starts one that matches the default URL). Set
TEST_DATABASE_URL to use another. Each test gets its own schema in that database, with the dashboard's
migrations applied, and the schema is dropped afterwards, so tests cannot see each other's data.
"""
import asyncio
import importlib.util
import itertools
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_config          # noqa: E402
from bot.db import DB                        # noqa: E402
from bot.grid import GridConfig, day_cutoff, parse_hm, run_slots   # noqa: E402
from bot.services import Ctx                 # noqa: E402
from bot.solver_io import build_signups, fingerprint   # noqa: E402

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
ORGANIZER_ROLE_ID = 777


def run_async(coro):
    return asyncio.run(coro)


class FakeResponse:
    """Stands in for discord.InteractionResponse: records what the handler did."""

    def __init__(self):
        self.done = False
        self.sent, self.edits, self.modals = [], [], []

    def is_done(self):
        return self.done

    async def send_message(self, content=None, **kwargs):
        self.done = True
        self.sent.append({"content": content, **kwargs})

    async def edit_message(self, **kwargs):
        self.done = True
        self.edits.append(kwargs)

    async def defer(self, **kwargs):
        self.done = True

    async def send_modal(self, modal):
        self.done = True
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})


class FakeUser(SimpleNamespace):
    """A Discord member: `dms` collects what the bot sent them; dm_closed=True makes user.send fail like closed DMs."""

    async def send(self, content=None, **kwargs):
        if self.dm_closed:
            raise RuntimeError("Cannot send messages to this user")
        self.dms.append(content)


class FakeInteraction:
    def __init__(self, user_id=1, name="Tester", organizer=False, role_ids=(), guild_id=100, dm_closed=False,
                 channel_id=None):
        perms = SimpleNamespace(manage_guild=organizer, administrator=False)
        self.guild_id, self.channel_id = guild_id, channel_id
        self.user = FakeUser(id=user_id, display_name=name, guild_permissions=perms,
                             roles=[SimpleNamespace(id=r) for r in role_ids], dms=[], dm_closed=dm_closed,
                             guild=SimpleNamespace(id=guild_id))
        self.response, self.followup = FakeResponse(), FakeFollowup()

    async def edit_original_response(self, **kwargs):
        self.response.edits.append(kwargs)

    @property
    def texts(self):
        """Every text the user would see, in order."""
        out = [m["content"] for m in self.response.sent] + [m["content"] for m in self.response.edits if "content" in m]
        return out + [m["content"] for m in self.followup.sent]

    @property
    def text(self):
        return "\n".join(t for t in self.texts if t)


class FakeAttachment:
    def __init__(self, data: bytes, filename="draft.json", size=None):
        self._data, self.filename = data, filename
        self.size = len(data) if size is None else size

    async def read(self):
        return self._data


def organizer(**kw):
    return FakeInteraction(organizer=True, **kw)


def player(user_id, name=None, **kw):
    return FakeInteraction(user_id=user_id, name=name or f"Player {user_id}", **kw)


def _load_dashboard_migrate():
    """The dashboard owns the schema and the bot never builds it, so tests borrow the dashboard's migration runner
    (loaded by path: it is plain standard-library code, and importing `app` would drag in the dashboard's config)."""
    path = Path(__file__).resolve().parent.parent / "dashboard" / "server" / "app" / "migrate.py"
    spec = importlib.util.spec_from_file_location("dashboard_migrate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard_migrate = _load_dashboard_migrate()


def _test_database_url(root):
    """TEST_DATABASE_URL, else the docker-compose database: POSTGRES_USER / POSTGRES_PASSWORD from the environment
    or from a .env file (repo root or dashboard/server), host localhost, database `raidtest`."""
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    from dotenv import dotenv_values
    env = {}
    for path in (root / ".env", root / "dashboard" / "server" / ".env"):
        env.update(dotenv_values(path))
    user = os.environ.get("POSTGRES_USER") or env.get("POSTGRES_USER") or "postgres"
    password = os.environ.get("POSTGRES_PASSWORD") or env.get("POSTGRES_PASSWORD") or "postgres"
    return make_conninfo(host="localhost", port=5432, dbname="raidtest", user=user, password=password)


def _connect_admin(url):
    """Connect to the test database; the default `raidtest` is created on the spot if the server lacks it."""
    try:
        return psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as e:
        if "does not exist" not in str(e) or conninfo_to_dict(url).get("dbname") != "raidtest":
            raise
    with psycopg.connect(make_conninfo(url, dbname="postgres"), autocommit=True, connect_timeout=5) as server:
        server.execute("CREATE DATABASE raidtest")
    return psycopg.connect(url, autocommit=True, connect_timeout=5)


TEST_DATABASE_URL = _test_database_url(Path(__file__).resolve().parent.parent)
_schema_ids = itertools.count(1)


@pytest.fixture(scope="session")
def pg_admin():
    try:
        conn = _connect_admin(TEST_DATABASE_URL)
    except psycopg.Error as e:
        pytest.exit(f"Cannot reach the test database ({e}).\nStart one with `docker compose -f "
                    f"dashboard/server/docker-compose.yml up -d`, or point TEST_DATABASE_URL at any empty "
                    f"PostgreSQL database.", returncode=2)
    conn.execute("SET synchronous_commit = off")       # test data: no need to wait for the disk
    yield conn
    conn.close()


def scratch_schema(pg_admin, migrated=True):
    """Make a new empty schema and return (connection string that uses only it, its name)."""
    name = f"t{os.getpid()}_{next(_schema_ids)}"
    pg_admin.execute(f'CREATE SCHEMA "{name}"')
    # synchronous_commit=off: a commit doesn't wait for the disk (test data is thrown away; ~2x faster suite)
    url = make_conninfo(TEST_DATABASE_URL, options=f"-c search_path={name} -c synchronous_commit=off")
    if migrated:
        with psycopg.connect(url, autocommit=True) as conn:
            dashboard_migrate.apply_migrations(conn)
    return url, name


@pytest.fixture
def unmigrated_url(pg_admin):
    """A private schema with nothing in it: what a database nobody has migrated looks like."""
    url, name = scratch_schema(pg_admin, migrated=False)
    yield url
    pg_admin.execute(f'DROP SCHEMA "{name}" CASCADE')


@pytest.fixture
def db_url(pg_admin):
    """Connection string for a private, migrated schema. Open it as many times as you like (a 'restart')."""
    url, name = scratch_schema(pg_admin)
    yield url
    pg_admin.execute(f'DROP SCHEMA "{name}" CASCADE')


def _prepare_reset(pg_admin, name):
    """The statements that empty this schema: (lock, find used tables, find used sequences, table -> quoted name)."""
    tables = {r[0]: f'"{name}"."{r[0]}"' for r in pg_admin.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = %s AND tablename <> 'schema_migrations'", (name,))}
    for t in tables.values():        # no vacuum: rows go after the deleted ones, so they come back in insert order
        pg_admin.execute(f"ALTER TABLE {t} SET (autovacuum_enabled = false)")
    lock = "LOCK TABLE " + ", ".join(tables.values()) + " IN ACCESS EXCLUSIVE MODE"
    used = " UNION ALL ".join(f"SELECT '{t}' WHERE EXISTS (SELECT 1 FROM {q})" for t, q in tables.items())
    return lock, used, tables


def _empty(pg_admin, name, lock, used, tables):
    """Delete the rows a test left and restart its ids. Only the tables it used are touched: TRUNCATE of all of them
    made new files for every table and index, which took longer than most tests."""
    with pg_admin.transaction():
        pg_admin.execute("SET LOCAL lock_timeout = '5s'")
        pg_admin.execute(lock)                         # waits for (or finds out about) a connection left busy
        full = [r[0] for r in pg_admin.execute(used)]
        if full:                                       # one statement: foreign keys are checked when all are gone
            pg_admin.execute("WITH " + ", ".join(f"d{i} AS (DELETE FROM {tables[t]})" for i, t in enumerate(full))
                             + " SELECT 1")
        pg_admin.execute("SELECT setval(format('%%I.%%I', schemaname, sequencename)::regclass, start_value, false) "
                         "FROM pg_sequences WHERE schemaname = %s AND last_value IS NOT NULL", (name,))


@pytest.fixture(scope="session")
def _shared_schema(pg_admin):
    """One migrated schema per test process, emptied before each test that uses it (much faster than migrating a
    new schema per test). Holds [url, name, how to empty it] so a stuck reset can swap in a fresh one."""
    state = []

    def fresh():
        if state:                                      # disconnect whoever still holds it, or the DROP waits forever
            pg_admin.execute("SELECT pg_terminate_backend(pid) FROM (SELECT DISTINCT l.pid FROM pg_locks l "
                             "JOIN pg_class c ON c.oid = l.relation JOIN pg_namespace n ON n.oid = c.relnamespace "
                             "WHERE n.nspname = %s AND l.database = (SELECT oid FROM pg_database WHERE datname = "
                             "current_database())) busy", (state[1],))
            pg_admin.execute(f'DROP SCHEMA IF EXISTS "{state[1]}" CASCADE')
        url, name = scratch_schema(pg_admin)
        state[:] = [url, name, _prepare_reset(pg_admin, name)]
    fresh()
    yield state, fresh
    pg_admin.execute(f'DROP SCHEMA IF EXISTS "{state[1]}" CASCADE')


@pytest.fixture
def shared_db_url(pg_admin, _shared_schema):
    """A migrated schema with every table empty and ids restarted: the same start as a new schema. A test that
    left a connection busy (so the tables cannot be emptied within a few seconds) gets a newly migrated schema."""
    state, fresh = _shared_schema
    _, name, how = state
    try:
        _empty(pg_admin, name, *how)
    except psycopg.errors.LockNotAvailable:
        fresh()
    return state[0]


@pytest.fixture(autouse=True)
def test_prog_points(monkeypatch):
    """Every DB the tests open builds its fights from a small fixed UWU file (the 19 old checkpoints plus the
    automatic Clear), not from the real prog_points/ folder, so edits to the real file do not break the tests."""
    import bot.db
    monkeypatch.setattr(bot.db, "PROG_POINTS_DIR", Path(__file__).resolve().parent / "fixtures" / "prog_points")


@pytest.fixture
def cfg(tmp_path, shared_db_url):
    c = load_config(env={})
    c["database_url"] = shared_db_url
    c["home_guild_id"] = 100                     # the guild every test run belongs to: the .env defaults apply to it
    c["export_dir"] = str(tmp_path / "exports")
    c["ask_timezone_first"] = False              # tests about signing up skip the first-signup timezone question
    # A frozen copy of the committed prog_points/ folder: tests that know files point by point don't break while the
    # real files are being edited. test_every_bundled_prog_point_file_loads_... still checks the real ones.
    c["prog_points_dir"] = str(Path(__file__).resolve().parent / "fixtures" / "real_prog_points")
    return c


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def ctx(cfg, clock):
    db = DB(cfg["database_url"])
    yield Ctx(db=db, cfg=cfg, grid=GridConfig.from_config(cfg), now=lambda: clock["now"])
    db.close()


def evening_before_cutoffs(slots, cfg, days_before=1):
    """The real default: each day closes at 23:59 Eastern the evening before."""
    return {d: day_cutoff(date.fromisoformat(d), parse_hm(cfg["cutoff_time"]), days_before, cfg["timezone"])
            for d in sorted({s.key[:10] for s in slots})}


@pytest.fixture
def make_run(ctx):
    """Create a run directly in the DB. Days 2026-11-01 (a DST change day) to 2026-11-03 by default.

    By default every day shares one cutoff (`deadline`, 2026-10-30 22:00 UTC); pass `cutoffs`
    ({'2026-11-02': datetime}) for per-day cutoffs, or `per_day=True` for the real evening-before ones.
    """
    def _make(name="UWU week 1", start=date(2026, 11, 1), end=date(2026, 11, 3), status="open", guild_id=100,
              earliest=None, latest=None, deadline=None, cutoffs=None, per_day=False, fight_id=1):
        slots = run_slots(start, end, ctx.grid, earliest, latest)
        if cutoffs is None:
            if per_day:
                cutoffs = evening_before_cutoffs(slots, ctx.cfg)
            else:
                shared = deadline or datetime(2026, 10, 30, 22, 0, tzinfo=timezone.utc)
                cutoffs = {d: shared for d in sorted({s.key[:10] for s in slots})}
        run_id = ctx.db.create_run(
            guild_id=guild_id, name=name, fight_id=fight_id, start_date=start, end_date=end,
            cutoffs=cutoffs, slots=slots,
            created_by=1, earliest=earliest, latest=latest, now=NOW)
        if status != "draft":
            ctx.db.set_run_status(run_id, status)
        return ctx.db.run(run_id)
    return _make


def add_player(ctx, run, uid, roles, prog, keys, name=None, per_day=2, per_run=4, drop=0):
    """Register a player with a profile, ticks and limits."""
    ctx.db.upsert_player(uid, name or f"Player {uid}", roles=roles, prog_index=prog, fight_id=run["fight_id"], now=NOW)
    for day in sorted({k[:10] for k in keys}):
        ctx.db.set_day_availability(run["id"], uid, day, [k for k in keys if k[:10] == day])
    ctx.db.set_limits(run["id"], uid, ctx.cfg, max_per_day=per_day, max_per_run=per_run, drop_checkpoints=drop)


def fill_one_party(ctx, run, slot_key="2026-11-02T17:00", first_id=1, prog=0):
    """Eight players (the seven-role party) who all ticked the same slot."""
    roles = ["main_tank", "off_tank", "regen", "shield", "melee", "melee", "ranged", "caster"]
    for i, r in enumerate(roles):
        add_player(ctx, run, first_id + i, [r], prog, [slot_key])
    return list(range(first_id, first_id + 8))


SLOT = "2026-11-02T17:00"


def draft_for(ctx, run, ids, **overrides):
    """A hand-made solver draft for the current signups: one party, ids in role order."""
    data, _ = build_signups(ctx.db, run, ctx.cfg)
    roles = ["main_tank", "off_tank", "regen", "shield", "melee", "melee", "ranged", "caster"]
    draft = {"version": 1, "input_fingerprint": fingerprint(data),
             "parties": [{"slot": SLOT, "party": 0, "target": {"index": 0, "name": "P1 Fresh"},
                          "members": [{"player": i, "role": r, "helper": False, "placed_down": False, "distance": 0}
                                      for i, r in zip(ids, roles)]}],
             "unfilled_slots": [{"slot": "2026-11-02T18:30", "reason": "Only 0 signed up; 8 needed."}],
             "unmatched_players": []}
    draft.update(overrides)
    return draft


# ---------------------------------------------------------------- per-day helpers

S1 = "2026-11-01T17:00"      # Sun 1 Nov (the day clocks fall back)
S2 = SLOT                    # Mon 2 Nov
S3 = "2026-11-03T17:00"      # Tue 3 Nov
ROLES_8 = ["main_tank", "off_tank", "regen", "shield", "melee", "melee", "ranged", "caster"]


def add_party_players(ctx, run, keys, first_id=1, **kw):
    """Eight players with a full party's roles, all ticking `keys`. Returns their ids as strings."""
    for i, r in enumerate(ROLES_8):
        add_player(ctx, run, first_id + i, [r], 0, keys, **kw)
    return [str(first_id + i) for i in range(8)]


def draft_for_day(ctx, run, day, slot, ids, **overrides):
    """A hand-made solver draft for one day's current signups: one party in `slot`, ids in role order."""
    data, _ = build_signups(ctx.db, run, ctx.cfg, day)
    draft = {"version": 1, "input_fingerprint": fingerprint(data),
             "parties": [{"slot": slot, "party": 0, "target": {"index": 0, "name": "P1 Fresh"},
                          "members": [{"player": i, "role": r, "helper": False, "placed_down": False, "distance": 0}
                                      for i, r in zip(ids, ROLES_8)]}],
             "unfilled_slots": [], "unmatched_players": []}
    draft.update(overrides)
    return draft


def at(clock, text):
    """Set the fake clock to 'YYYY-MM-DDTHH:MM' UTC."""
    clock["now"] = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
    return clock["now"]


def confirm(ctx, run, day=None):
    """What /draft approve does to the database: the draft parties (of one day, or all) become confirmed."""
    days = [day] if day else sorted({s["slot_key"][:10] for s in ctx.db.run_slots(run["id"])})
    return sum(ctx.db.confirm_day(run["id"], d) for d in days)


async def pick_roles(view, interaction, roles):
    """Do what a player does on the Roles page: turn these roles on (and the others off), then go back."""
    from bot.services import split_roles
    from bot.views import RolesPage
    page = RolesPage(view)
    player = view.ctx.db.get_player(view.user_id)
    have = set(split_roles(player["roles"])) if player else set()
    for role in [r for r in roles if r not in have] + [r for r in have if r not in roles]:   # add first: one stays on
        await next(b for b in page.role_buttons if b.role == role).callback(interaction)
    await page.back.callback(interaction)


def shown(it):
    """Everything an interaction showed, cards included: content, then each embed's title, description and fields."""
    out = list(it.texts)
    for m in it.response.sent + it.response.edits + it.followup.sent:
        for e in m.get("embeds") or ([m["embed"]] if m.get("embed") else []):
            out += [e.title or "", e.description or ""]
            out += [f"{f.name}\n{f.value}" for f in e.fields]
    return "\n".join(t for t in out if t)
