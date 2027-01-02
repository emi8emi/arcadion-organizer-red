# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Discord bot (discord.py) for organizer-run FFXIV raid events: signups → per-day export → external CP-SAT solver →
draft import → confirmations → approval (one thread per slot) → party end, ratings, swaps, FFLogs prog scoring.
Behaviour is documented in `README.md` (setup, architecture, schema rules) and `docs/` (`running-events.md`,
`event-spec.md`, `feedback-and-scoring.md`); read the relevant section before changing a feature, and update it
afterwards.

## Commands

```bash
uv sync                                              # Python 3.11+, one shared env (package = false, nothing installed)
(cd dashboard/server && docker compose up -d)        # local PostgreSQL 16 for dev and tests
uv run pytest                                        # whole suite, in parallel (-n auto; ~2-4 min; needs PostgreSQL)
uv run pytest tests/test_grid.py::test_name -q -n0   # one test (-n0: no worker start-up)
uv run python -m bot                                 # run the bot (needs .env: DISCORD_TOKEN, DATABASE_URL, GUILD_ID)
(cd dashboard/server && uv run python -m app.migrate)   # apply schema migrations (bot refuses to start otherwise)
uv run python -m bot.seed --run "test1"              # 7 fake players to fill a party; --remove deletes them
uv run python -m tools.progpoint_editor UWU          # local editor for prog_points/UWU.json (finds and caches FFLogs pulls)
docker compose up -d --build                         # bot + db + migrate; test stack: -p arcadion-test --env-file .env.test
```

Dashboard: `cd dashboard/server && uv run uvicorn app.main:app --port 8000`; web (SvelteKit 5): `cd dashboard/web && npm run dev`
(proxies `/api` to :8000). Dashboard auth tests need its env: `cd dashboard/server && uv run --with pytest python -m
pytest` (skipped from the root).

Tests: each test process migrates one Postgres schema and empties its tables before each test (`shared_db_url`;
the plain `db_url` fixture still gives a fresh schema for tests that look at migrations). DB URL comes
from `TEST_DATABASE_URL`, else `POSTGRES_USER`/`POSTGRES_PASSWORD` from `.env`. Tests that run the real solver
need `../raid-solver` (private repo `arcadion-solver`) and are skipped without it. No test talks to Discord. CI runs
`uv run pytest -q -rs` on 3.11 and 3.13.

## Architecture

- **Two programs, one PostgreSQL.** The bot (`bot/`) and the dashboard (`dashboard/server`, FastAPI; `dashboard/web`,
  Svelte, only login + run list so far) share the database.
- **The dashboard owns the schema.** Tables change only via a new numbered file in
  `dashboard/server/app/migrations/000N_name.sql` (never edit an applied one; checksums are enforced). Keep changes
  additive. In the same change that makes the bot use new schema, bump `REQUIRED_SCHEMA_VERSION` in `bot/db.py` to
  the new migration number; the bot never creates/alters tables and refuses to start on an older schema.
- **Schema conventions:** timestamps are UTC ISO-8601 TEXT, flags INTEGER 0/1, Discord ids TEXT, run names unique
  per guild case-insensitively. Bot SQL uses `?` placeholders, translated to psycopg by `bot/pg.py`
  (which also provides `Row` and transaction handling). All SQL lives in `bot/db.py` (`DB` class).
- **DB calls are synchronous on the Discord event loop.** Don't add heavy query loops to interaction handlers;
  Discord needs an answer within 3 s.
- **Layering:** `bot/commands.py` registers slash commands as thin wrappers → logic in `handlers.py` (and
  `character_handlers.py`, `run_edit.py`, `hub.py`, `helper_panel.py`, …). Handlers take a `Ctx`
  (`bot/services.py`: db, cfg, grid, injectable `now`, `get_channel`, `send_dm`, `role_members`) so tests can call
  them with fake interactions (`tests/conftest.py`: `FakeInteraction`, fixed `NOW`). Put new logic where it can be
  called with a `Ctx`, not inside discord decorators.
- **Persistent buttons** are `discord.ui.DynamicItem`s registered in `RaidBot.setup_hook` (`bot/app.py`); new
  buttons that must survive restarts need adding there.
- **Background work:** `reminder_loop` (every minute: snapshots at day cutoffs, auto-end parties, rating prompts,
  confirmation reminders, scheduled openings, FFLogs health, prog map refresh/purge, export reminders; each step
  isolated in try/except) and a separate `prog_loop` running queued FFLogs jobs (`prog_queue.py`, `prog_map.py`).
- **Prog point conditions** (`bot/progpoints.py`): `cast`, `hp` (per enemy), `buff` (enemy auras), `phase`, `time`,
  `kill`. `progpoints.py`, `prog_scorer.py` and `fflogs_api.py` began as copies from a separate tool but are the bot's
  own now; the editor (`tools/progpoint_editor/`) scores through them, so there is no second copy to keep in sync.
  The scorer downloads HP (`includeResources`) and auras only for fights whose file uses `hp` / `buff`.
- **FFLogs prog map:** fights to map are prog point files with an `fflogs` block (all encounter ids per expansion,
  zone, difficulty, `part` for split fights). Progress is keyed by Lodestone id and read through currently linked
  characters. Measure FFLogs costs with `rateLimitData.currentRequest` (`prog_map.CostMeter`); `recentReports` stops at
  500 reports (pages 1–5 of 100). State lives in the DB so restarts
  neither repeat nor forget.
- **Per-guild settings:** `server_setting()` in `services.py` resolves a guild's `/settings` value, falling back to
  `.env` defaults only for the home guild (`GUILD_ID`). Never let one guild's channels/roles leak to another;
  player profiles (roles, prog, characters) are deliberately shared across guilds.
- **Dropdowns hold 25 options:** build them from data with `bot/paged_select.py` (`PagedSelect`, or `chunks` in a modal), never
  a `[:25]` cut.
- **Missing channels never crash:** use `find_channel()` (returns None) and tell the organizer instead.
- **Time:** the slot grid is in `bot/grid.py` (America/New_York, DST-safe); each run day has its own cutoff, and at
  cutoff the day's signups are frozen in a snapshot (`snapshots.py`).

## Solver contract (`../raid-solver`, talked to only via JSON files)

- `solver_io.py` builds the export and the fingerprint (SHA-256 of signups). Export must not depend on the clock;
  any signup-affecting change must change the fingerprint. Import validates the draft against signups.
- `solver_run.py` runs `solve.py` as a subprocess when a day closes (`/solver`, decided by the bot's host).
  `unmatched_players[].why` (`code`, `roles`) is worded for players by `no_party.py`; never show players the solver's
  `reason` text, it can mention dislikes.
- Must stay in sync with the solver: `solver_phase_cross_cost` in `config.json` = solver's `phase_cross_cost` (3),
  and the 8-seat `party` (main_tank, off_tank, regen, shield, melee×2, ranged, caster).
- Fights and checkpoints are data in `prog_points/<SHORT>.json`, synced to the DB on every bot start (not SQL).
  The export's `fight.checkpoints[]` carry the file's `tags` when a point has any; the solver allows its phase bump
  (last checkpoint of a phase → first of the next) only from a point tagged `enrage`. Tags are in the fingerprint.
- `pairs` (`[[id, id]]`, made by organizers, `bot/pairs.py`) is optional and in the fingerprint; the solver rewards them.
- `players[].scores` may carry `ready_prog` / `max_prog` (prog trust, `bot/trust.py`) and `unready_scale` (high trust);
  the solver caps at max and charges `unready` (times `unready_scale`, default 1) above ready. Scores stay outside the
  fingerprint on both sides.

## Config

`config.json` holds tunables; `.env` holds secrets and overrides (see the README "Settings" table).
`DEBUG_COMMANDS=1` registers `/debug` commands.
