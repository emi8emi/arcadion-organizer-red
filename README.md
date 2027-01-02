# Raid matchmaking bot

Organizer-run FFXIV raid events on Discord. Players sign up with their roles, prog checkpoint and the slots they
can play. Organizers watch a live heatmap, export each day's signups, run the solver (`../raid-solver/solve.py`),
import the draft, ask players to confirm, and approve it, which posts one thread per party.
Afterwards players end their party, rate each other, and organizers can swap people in and out.

**Status:** working end to end on a test server (signup, solver round trip, confirmations, party threads, swaps,
ratings, verified characters, FFLogs prog scoring). The dashboard is an early start: login and a read-only run list.
See "What is not built yet".

## How it fits together

```
 Discord  <-->  bot (python -m bot)  <-->  PostgreSQL  <-->  dashboard (FastAPI + Svelte)
                                              ^
                                              |  schema: numbered SQL files, applied by the dashboard
                                              +--- dashboard/server/app/migrations/
```

* **The database is PostgreSQL**, shared by both programs, which may run on different machines.
* **The dashboard owns the schema.** Tables are changed only by adding a numbered migration under
  `dashboard/server/app/migrations/`; the dashboard applies them on startup (or `python -m app.migrate`). The bot
  never creates or alters tables: it checks the database is migrated far enough and refuses to start if not.
* Fights and their checkpoints are data, not schema: the bot syncs them from `prog_points/*.json` on every start.
* The solver (`../raid-solver`) is a separate program that the bot talks to only through JSON files.

> **Warning: the bot's database calls are synchronous.** The bot talks to PostgreSQL with a blocking driver, on the
> same thread that runs Discord's event loop. Each query waits for a network round trip, and one command can run
> many queries (an export, `/draft approve` and `/party dashboard` read a lot). While the bot waits it handles
> nothing else, and Discord wants a command answered within 3 seconds.
>
> * Database on the **same machine or the same local network** (about 1 ms per query): you will not notice.
> * Database **far away** (50 to 200 ms per query, such as a hosted database in another region): heavy commands
>   can run past 3 seconds and show "The application did not respond", everyone else waits meanwhile, and the
>   once-a-minute loop (reminders, snapshots, auto-ending parties) slows down.
> * So: **run the bot and PostgreSQL close together**, and put the distance between the dashboard and the
>   database instead (the dashboard serves each request on its own thread, so it is not affected). Measure before
>   you commit to a setup: `psql "$DATABASE_URL" -c '\timing on' -c 'select 1'` should say a few milliseconds.
> * If the bot ever has to talk to a distant database, the fix is to move the database work off the event loop
>   (an async driver or running handlers' database calls in threads). That is not done yet.
> * If the database is unreachable a command fails with an error; the connection is re-opened once on a dropped
>   connection, not retried further. A database restart is therefore survivable, an outage is not.

## Run it

1. Create an application at <https://discord.com/developers/applications>, add a Bot, copy its token.
2. Invite it to a test server with the scopes `bot` and `applications.commands` (no privileged intents).
   The bot needs these permissions in the channels it posts to (the parties channel and the reminder channel):
   **View Channel**, **Send Messages**, **Create Public Threads** and **Send Messages in Threads**.
   `/draft approve` creates one thread per party, so without the two thread permissions it can confirm a day
   but cannot post the parties. To remove swapped-out players from a thread and to delete old party threads
   (`thread_cleanup_days`) it also needs **Manage Threads**.
   A missing permission is never final: what Discord refused (party threads and messages, confirmation requests,
   the opening announcement, rate buttons, thread changes and deletes, the player panel) is stored and retried every
   `retry_minutes`. The reminder channel is told once per channel, and again when it works; `/settings retry` tries
   everything now, and `/settings show` counts what is waiting.
3. **Start PostgreSQL.** For development, the compose file in `dashboard/server` starts PostgreSQL 16 on
   `localhost:5432` with a `raidbot` database for the bot and the dashboard:

   ```bash
   cd dashboard/server
   cp .env.example .env          # set POSTGRES_USER and POSTGRES_PASSWORD (and the Discord settings, step 5)
   docker compose up -d
   cd ../..
   ```

   Put the same user and password in both `.env` files, inside `DATABASE_URL`
   (`postgresql://USER:PASSWORD@localhost:5432/raidbot`). It is for local use only. For a real server use your own
   database with your own credentials and add `?sslmode=require` to the URL.
4. **Configure and migrate.** You need [uv](https://docs.astral.sh/uv/) and Python 3.11+.

   ```bash
   uv sync
   cp .env.example .env          # edit it: DISCORD_TOKEN, DATABASE_URL, and GUILD_ID for instant command sync
   cd dashboard/server && uv run python -m app.migrate && cd ../..
   uv run python -m bot
   ```

   `.env` is git-ignored. Never paste the token or the database password anywhere else. The migrate step is also
   done by the dashboard on its own startup; run it by hand when you start the bot first, and again after pulling a
   change that adds a file to `dashboard/server/app/migrations/`. The bot's message when it refuses to start says
   the same.
5. **The dashboard** (optional; the bot does not need it running):

   ```bash
   cd dashboard/server
   cp .env.example .env          # Discord OAuth settings, SESSION_SECRET and the same DATABASE_URL as the bot
   uv run uvicorn app.main:app --port 8000
   ```

   Only organizers (the role in `ORGANIZER_ROLE_ID`) can log in. The Svelte app in `dashboard/web` is a login
   page and a run list so far. For development run `npm install && npm run dev` in `dashboard/web` and open
   `http://localhost:5173` (it forwards `/api` to port 8000, so `BASE_URL` stays `http://localhost:5173`). After
   `npm run build` the API serves the built app itself at `http://localhost:8000`; restart uvicorn after building.

### With Docker

One command runs the bot with its own PostgreSQL, migrations included:

```bash
cp .env.example .env        # fill DISCORD_TOKEN, POSTGRES_USER and POSTGRES_PASSWORD (letters and digits only)
docker compose up -d --build
docker compose logs -f bot
```

Logs go to the system journal, so they are kept after `docker compose down` and reboots: read older ones with
`journalctl CONTAINER_NAME=arcadion-bot-1 --since "2 hours ago"` (`-b -1` for the boot before). Without journald
(Docker Desktop, some servers), put `LOG_DRIVER=json-file` in `.env`.

Three services start in order: `db` (PostgreSQL 16, data in the `arcadion_pgdata` volume, not exposed to your
machine), `migrate` (runs the dashboard's migrations once and exits) and `bot`. The containers build their own
`DATABASE_URL`, so the one in `.env` (for running without Docker) is ignored. `config.json` and `prog_points/` are
mounted from this folder: edit them and run `docker compose restart bot`. After pulling new code run
`docker compose up -d --build`; it migrates before the bot starts. Update, restart and stop with
`docker compose pull|restart|down` (`down -v` also deletes the database).

**A separate test bot and database:** make `.env.test` with the test bot's own `DISCORD_TOKEN`, its test `GUILD_ID` and
different database credentials, then run `docker compose -p arcadion-test --env-file .env.test up -d --build`. The
project name gives it its own containers and its own database volume, so nothing is shared with the main one.

The dashboard is not in this compose file yet. It migrates the same database when it runs, so running both is safe.

### Settings

`config.json` holds the tunables (grid hours, default limits, cutoff times, vote and confirmation windows, ...).
`.env` holds secrets and overrides. People with **Manage Server** are always organizers.

| `.env` key | What |
| --- | --- |
| `DISCORD_TOKEN` | the bot's token (required) |
| `DATABASE_URL` | PostgreSQL URL shared with the dashboard (required), `postgresql://user:password@host:5432/raidbot` |
| `GUILD_ID` | your **home server**: commands sync to it only (instant) and the three defaults below belong to it. Leave it empty to run in every server (commands sync globally, up to an hour) |
| `ORGANIZER_ROLE_ID`, `REMINDER_CHANNEL_ID`, `PARTIES_CHANNEL_ID` | defaults for the home server (`GUILD_ID`) only; `/settings` sets them per server without editing files. Without `GUILD_ID` they are ignored (the bot warns at startup) |
| `FFLOGS_CLIENT_ID`, `FFLOGS_CLIENT_SECRET` | FFLogs API client, needed for character lookups and prog scoring |
| `MEMBERS_INTENT` | `1` lets the bot read who holds a fight's helper role (so they count as helpers). It needs the **Server Members Intent** switched on for the bot in the Discord Developer Portal first, otherwise the bot fails to start. Off by default; granted helpers work without it |
| `ALLOW_MAX_PER_RUN` | `1` shows the "Max parties per run" field in the Limits form (config key `enable_per_run_limit`); off by default |
| `SOLVER_DIR` | where `solve.py` is, default `../raid-solver` (config key `solver_dir`). In Docker the folder next to the repo is mounted; `SOLVER_PATH` names another one. Without it every day is solved by hand |
| `SOLVER_USER_ID` | the Discord user who decides when the solver runs (`/solver` and the request DM); default: the bot's owner |
| `DEBUG_COMMANDS` | `1` registers the organizer `/debug` testing commands |
| `FFLOGS_TEST_COMMAND` | `1` registers `/fflogs test`, for players to test the FFLogs check on any group (config key `fflogs_test_command`); off by default |

**`config.json` keys:** `cutoff_time`, `cutoff_days_before`, `reminder_channel_id` (env `REMINDER_CHANNEL_ID`),
`reminder_interval_minutes`, `organizer_role_id`, `parties_channel_id` (env `PARTIES_CHANNEL_ID`),
`lyrics_cache` (`data/luneby.db`) and `lyrics_timeout_seconds` (3: the opening announcement's lyric footer comes from luneby, one source per server with `/settings set lyrics`, a Spotify/YouTube playlist URL or an artist name; a lyric slower than this is left out), `retry_minutes` (10) and `retry_days` (7: Discord actions refused for a missing permission are retried this often, and dropped after this long; `bot/retries.py`), `thread_cleanup_days` (2: a party's thread is deleted that many days after the party ended, and ratings close then; 0 = never, and ratings close after `vote_window_hours`; per server with `/settings set thread_cleanup_days`), `vote_window_hours` (72), `vote_expiry_days` (90), `vote_floor` (3), `feedback_weights`, `holdback_weights`, `holdback_min_reporters` (2), `holdback_suggest_reporters` (2), `demote_*`, `prog_*` (FFLogs lookups and the prog map: `prog_cache_days`, `prog_refresh_days`, `prog_register_budget_share`, `prog_party_budget_share`, `prog_party_search_points`, `prog_party_min_members` (4), `prog_party_sure_members` (6), `prog_job_max_errors`; see [docs/feedback-and-scoring.md](docs/feedback-and-scoring.md)), `trust_*` and `rust_*` (prog trust: `trust_band_low` 0.4, `trust_band_high` 0.7, `trust_prior_weight` 3, `trust_momentum_days` 30, `trust_confirm_days` 30, `trust_grace_parties` 3, `trust_high_unready_scale` 0.5, `rust_days` [30, 90, 180], `rust_inactive_days` 14, `rust_cap_experienced` [10, 1], `rust_cap_some` 2; same doc), `cleanup_*` (cleanup passes: `cleanup_passes_needed` 3, `cleanup_proven_distance` 3, `cleanup_score_cap` 10; same doc), `export_votes` (false), `compat_min_parties` (3), `compat_prior` (2), `confirm_reminder_hours` (3), `ask_timezone_first` (true: ask a player without a timezone for it before their first signup), `cancel_undo_minutes` (15: how long Cancel event can be undone; less if a cancelled party starts sooner), `dm_on_confirm` (true).

**Deleted channels.** If a stored channel (parties, reminders, a party thread) is deleted or the bot loses access to it,
nothing crashes: `/draft confirm` and `/draft approve` say so (approve still saves the approval, players see their
party under `/myschedule`), a swap tells the organizer to notify the leaver themselves, and `/settings show` marks the
setting with a warning. Export reminders for a dead reminder channel are logged once (not every minute) and stay due, so
they go out as soon as `/settings set` points at a working channel. A deleted party thread stops its rating prompt after
one log line; players can still use `/rate`.

### Running in several servers

The bot works in any server it is invited to. Runs, the organizer role, the reminder channel and the parties
channel are all kept per server, and nothing from one server reaches another. To run it for several servers, leave
`GUILD_ID` empty and, in each new server, an admin (Manage Server) runs `/settings set` to pick the organizer role,
the reminder channel and the parties channel (and optionally `timezone`: the default for players who haven't set their own with `/availability timezone:`; New York otherwise, and per server unlike the channels). Until the reminder channel is set, that server gets no export
reminders (they are sent once it is set). What is shared on purpose: a player's profile (roles, prog, timezone (`players.tz`; the older `players.timezone` column is unused),
verified characters) follows them between servers, and every server writes to the same database. The dashboard is
still single-server: login and the run list use `DISCORD_GUILD_ID`. There is no allowlist: anyone who can invite
the bot can use it, so keep the bot private in the Discord developer portal if you do not want that.

**User panel.** `/settings set user_panel_channel:#channel` makes the bot post a message there and pin it. It is a card
with four buttons, private to whoever presses them and working after a restart: 📅 Availability (`/availability`),
🧙 Characters (one private message that updates in place: the list, a pending code with its steps, ➕ Add, ✅ Verify, remove),
🗓 My schedule (`/myschedule`) and 🕒 Timezone (common timezones by the names people use, like "Pacific (US)", with their time right now, the server's default, or
Other… to type one). The bot updates its posted panels at start-up, so changes appear without setting the channel
again; buttons of older panels keep working until then.
Setting the channel again replaces the message, moving it deletes the old one, and `/settings clear` with
"User panel channel" deletes it. The bot needs View Channel, Send Messages and Embed Links there, plus Pin Messages (or Manage
Messages) to pin; it warns if it cannot. The message id is stored in migration `0004_user_panel.sql`.

## Further docs

* [docs/running-events.md](docs/running-events.md): a run from start to finish, confirmations, helpers, snapshots, party threads (ending, editing, swapping) and characters.
* [docs/event-spec.md](docs/event-spec.md): the JSON document behind every event.
* [docs/feedback-and-scoring.md](docs/feedback-and-scoring.md): expectation reports, FFLogs prog lookups, demotion, scores and the older ratings.

## Commands

| Who | Command |
| --- | --- |
| players | `/availability` (roles, prog, slots), `/limits`, `/myschedule`, `/rate`, `/character add \| verify \| list \| remove` |
| organizers | `/run create \| edit \| hub \| spec \| status`, `/helper`, `/draft export \| import \| view \| confirm \| approve`, `/party import \| dashboard`, `/feedback summary \| player \| prog`, `/votes summary`, `/settings show \| set \| clear \| retry` (incl. the user panel channel) |
| organizers (needs `DEBUG_COMMANDS=1`) | `/debug complete \| setprog \| score \| sync_checkpoints \| apicost \| apilist` |

## The fingerprint check

`solve.py` stamps its output with a SHA-256 of the signups file it was given. On import the bot rebuilds the
current signups from its database, hashes them the same way and compares. Any change (a tick, a role, a prog,
a limit, a helper grant) changes the hash, so a stale draft cannot be imported. The export contains nothing
that depends on the clock, so exporting twice without changes gives the same hash. The bot also checks that
every party in the draft matches the signups (known slot and players, ticked slots, roles, party comp).

## Things that must stay in sync with the solver

* `solver_phase_cross_cost` in `config.json` must equal `phase_cross_cost` in `raid-solver/config.json` (3).
  The bot uses it to turn "OK with N checkpoints lower" into the solver's distance units.
* Fights and their checkpoints come from `prog_points/<SHORT>.json` (the files the prog point editor writes), not from SQL. On every start the bot creates the fight if it is new and, when a file changed, replaces its checkpoints and moves stored numbers (players' prog, signup snapshots, party targets, scorer results) to the new numbering by phase and name. Every fight gets a final `Clear` point (a kill) automatically. An optional `display_name` in the file is the name players see.

## Prog point editor

`prog_points/<SHORT>.json` files are made with a local editor:

```bash
uv run python -m tools.progpoint_editor UWU      # opens http://127.0.0.1:<port>/ in the browser
```

* **Logs:** find public pulls of the fight (clears, wipes, "ended in phase N", at most N per report) or paste a
  report link. Pulls are downloaded once (casts, every enemy's HP, enemy buffs/debuffs, deaths) into
  `.cache/progpoint-editor/<SHORT>/`. Archived reports (subscribers only) are left out of the search, and a pasted
  one is skipped without stopping the rest of the download. A pull FFLogs found no phase changes in, although it
  reached a later boss (it happens to whole reports: a pull that reached Bahamut called a P1 wipe), is marked
  "⚠ no phase data" and left out of every count.
* **Casts / Auras:** every enemy cast and every enemy buff/debuff across the cached pulls, sorted by how differently
  it shows up in two groups (clears vs wipes, or "split by point #k": did that point fire). Each occurrence shows its
  time since the phase start and how much it varies; clicking it makes a condition. A caster FFLogs names
  differently from report to report (a fight's invisible helper: "Alexander" in one report, "Bahamut Prime" in the
  next) is one "helper" row, matched by its in-game id; its conditions name no caster and count `nth` among every
  caster of that ability. Pulls cached before the editor kept those ids need **Re-download selected** for this.
  **merge same-name ids** (on by default, remembered by the browser) makes an ability one row even when the game
  picks between several ids for it cast by cast (DSR's Great Wyrmsbreath is 27956 or 27957): its conditions match by
  name and `nth` counts every variant. Turn it off to target one id.
  The Auras tab also has one **party** row per buff or debuff enemies put on players (TOP's "Critical Error", "Quickening
  Dynamis"): its conditions
  carry `"party": true`, and `nth` counts waves (every player one mechanic hits is one). Pulls cached before the
  editor downloaded these need **Re-download selected** (the tab says how many).
* **Grid / Timeline:** when each point fired in each pull (with an enemy's HP at that moment), and one pull's
  timeline (click a cast, an enemy's HP line, the time axis or a phase line to make a condition). "＋ kill
  condition" and "＋ phase reached…" (the pull entered that phase) need no click.
* Every point shows in how many clears and wipes it fires. Scoring is `bot/progpoints.py` itself, so the editor
  and the bot always agree. **Save** validates, keeps the `fflogs` block and other keys, renumbers `idx` and keeps a
  backup in the cache folder. The bot picks the file up on its next start.
* It uses the bot's FFLogs client (`FFLOGS_CLIENT_ID` / `FFLOGS_CLIENT_SECRET` in `.env`) and keeps to 600 points an
  hour (`--budget N`), stopping when FFLogs reports 75% of the client's hourly limit spent so the bot keeps the rest.
  `--ignore-bot-budget` drops both limits. Searching costs about 26 points per page of 25 reports.

Conditions: `cast`, `hp` (an enemy's HP at or below x%), `buff` (an aura put on or taken off an enemy, e.g. Titan's
"Woken", or with `"party": true` one enemies put on players), `phase`, `time`, `kill`; a point fires when all (or any) of its conditions did. See `bot/progpoints.py`.

**Gates (fight puzzles):** a point can have a 🧩 gate, the puzzle the fight needs solved before it (UCoB: Bahamut
≤ 60% during P3, or P5 enrages; UWU: all three primals Woken). Put it on the first point the puzzle matters for, using
"🧩 Add to selected point's gate" in the builder. A gate never changes anyone's prog: getting there without solving it
is still experience. Pulls that went past the gated point without solving it get "🧩✗" in the Grid and are
counted on the card. An `hp` condition can be limited to one phase (`phase`), the way casts and auras can.

## Layout

```
bot/                       the Discord bot (python -m bot)
  app.py, commands.py      client, command sync, the once-a-minute loops, slash command registration
  handlers.py              command logic without Discord decorators (what the tests call)
  services.py              Ctx (db, config, clock, Discord callbacks) passed to every handler
  views.py                 /availability menu and modals          party_views.py     party thread buttons
  confirm_views.py         Confirm / Can't make it buttons        dashboard.py       /party dashboard view
  db.py, pg.py             database layer and the psycopg wrapper (`?` placeholders, rows, transactions)
  grid.py                  slot grid (America/New_York, DST safe)  solver_io.py       export, import, fingerprint
  events.py, event_form.py  event spec (resolve, no Discord) and the guided /run create form
  openings.py              opening an event, its announcement, scheduled opening
  run_edit.py, hub.py      /run edit panel and /run hub overview      helper_panel.py   /helper panel
  party_edit.py            composition edits (one core for slot editor, export JSON, /party import)
  slot_editor.py           Edit composition: stage and apply edits to one slot's parties
  support.py               who needs support and whether their party gives it
  panel.py                 pinned user panel (buttons for players)
  snapshots.py, reminders.py, confirmations.py, parties.py, posting.py, heatmap.py
  shortage.py              before a day closes: who is missing for one more party
  solver_run.py            runs the solver when a day closes (/solver)  no_party.py     why a player has no party
  draft_view.py            see, approve or download a draft (/draft view and the "Draft ready" buttons)
  votes.py, holdbacks.py, scores.py   expectation reports, demotion, scores sent to the solver
  characters.py, character_handlers.py, lodestone.py, fflogs.py    characters and FFLogs lookups
  progscore.py, progpoints.py, prog_scorer.py, fflogs_api.py       prog points and the scorer
  prog_map.py              FFLogs prog map: kills, then the best pull of uncleared fights (cost-metered)
  prog_queue.py, prog_check.py      FFLogs lookup jobs (register, refresh, party end); /feedback prog
  prog_lookup.py           furthest-pull picking, used by /debug apilist and the cast scoring
  apicost.py               /debug apicost and apilist (FFLogs API point measurements)
  seed.py                  fake test players (python -m bot.seed)
dashboard/
  server/app/              FastAPI app: login (Discord OAuth), /api/runs, db.py (pool), migrate.py
  server/app/migrations/   THE SCHEMA: 0001_baseline.sql, 0002_..., one file per change
  server/tests/            tests for the migration runner
  web/                     SvelteKit app (login page and run list so far)
prog_points/               prog point files, one per fight
tools/progpoint_editor/    the prog point editor (python -m tools.progpoint_editor UWU)
docs/                      running events, event spec (+ JSON schema), feedback and scoring
tests/                     pytest suite for the bot
dashboard/server/docker-compose.yml   local PostgreSQL for development and tests
```

## Party roles

The default party is 8 seats: `main_tank`, `off_tank`, `regen`, `shield`, `melee` (x2), `ranged` and `caster`
(`party` in `config.json`). **The solver must use the same party**: `arcadion-solver` branch `seven-roles` (its
`config.json` has the same `party`). The old tank/healer/dps roles are gone: migration `0002_seven_party_roles.sql` adds the new
role check. It does not convert old parties (a "tank" could be either tank): a database that still has parties
with the old roles stops the migration with a message, so run `DELETE FROM parties;` first (test data only), then
start the dashboard again. The bot needs schema version 2.

## Testing alone with fake players

A full party needs 8 people on the same slot, one per seat: 1 main tank, 1 off tank, 1 regen healer, 1 shield
healer, 2 melee, 1 ranged and 1 caster. Players tick every role they can play and the solver fills each seat
exactly once. To try the whole flow with just your own account, seed 7 fake players into the bot's database and
be the eighth yourself:

```bash
uv run python -m bot.seed --run "test1"              # 7 fakes, one per seat except one melee (one is a helper); you play melee
uv run python -m bot.seed --run "test1" --you main_tank   # you play main tank, the fakes fill the other seats
uv run python -m bot.seed --remove                   # delete every fake player and all their rows
```

Options: `--count N` (more fakes, in whole parties), `--prog N` (their checkpoint, default 0 = P1 fresh; set yours
to match), `--helpers N`, `--slot KEY` (repeatable, to tick only some slots), `--guild-id`, `--database-url URL`.
Create the run first (`/run create`) and seed **before the day's cutoff**: after it a day's signups are frozen in
a snapshot, and the script skips days that have one. The script can run while the bot is running; run it again
to reset the fakes. Their ids are 19-digit numbers above 9e18 that no real account can have, and they are not
real server members, so posted parties show them as unknown-user mentions. You can rate a party that has them in it and name them in feedback, but they cannot rate. To see `/feedback summary`
(which hides party ratings of anyone in fewer than 3 rated parties) you need 3 real raters, or rows added by hand to
`party_ratings`.

## The database schema (owned by the dashboard)

All tables live in numbered SQL files in `dashboard/server/app/migrations/`, applied in order by
`dashboard/server/app/migrate.py` and recorded in `schema_migrations` with a checksum (an applied file that was
edited is refused). Each file runs in its own transaction, and two dashboards starting at once are safe (advisory
lock). The bot only checks that the database reaches `REQUIRED_SCHEMA_VERSION` in `bot/db.py`.

**To change the schema:**

1. Add the next file, `000N_short_name.sql`. Never edit one that has been applied anywhere.
2. Keep the change additive while the bot may be older than the dashboard: new tables, new columns that are
   nullable or have a default. To drop or rename something, first ship a bot that no longer uses it, then migrate.
3. In the same change that makes the bot use the new table or column, raise `REQUIRED_SCHEMA_VERSION` in
   `bot/db.py`. An older bot then refuses to start on an old database and tells you to migrate, instead of
   failing on a missing column halfway through a command.
4. Deploy the dashboard (or run `python -m app.migrate`) before starting the new bot.

Conventions: timestamps are UTC ISO-8601 strings in TEXT columns (they sort correctly as text), flags are INTEGER
0/1, Discord ids are TEXT, and run names are unique per server ignoring case. Queries in the bot are written with
`?` placeholders and translated by `bot/pg.py`. **Back up with `pg_dump`** before a migration you are unsure about:
the migration runner rolls a failed file back, but it cannot undo one that succeeded.

## Tests

```bash
(cd dashboard/server && docker compose up -d)   # PostgreSQL; the tests create their own `raidtest` database
# or set TEST_DATABASE_URL to any empty database. Otherwise POSTGRES_USER / POSTGRES_PASSWORD are read from .env.
uv run pytest
```

Tests run in parallel (`-n auto`, pytest-xdist). Each test process migrates its own schema once and empties every
table before each test, so tests cannot see each other's data and nothing is left behind; the whole suite (750+
tests) takes about 4 minutes. For a single test, add `-n0` to skip starting the workers. The suite covers the grid
(including both DST-change days), the database layer and its Postgres wrapper, the export and fingerprint, draft
import and its refusals, confirmations, party actions and swaps, the heatmap, characters, prog scoring, and every
command handler and menu callback using fake Discord interactions, plus the dashboard's migration runner
(`dashboard/server/tests`). One test runs the real `solve.py` and imports its output (skipped if `../raid-solver`
is missing). No test connects to Discord.

## What is not built yet

* The bot and the database must be run close together, because database calls block the event loop (see the warning
  at the top).
* `helper_seeds` is an unused table; pairs are in `player_pairs`.
* A way to set `actual_minutes` when a slot ends early (the votes and auto-end already honour it when set).
* Each day is solved on its own, so a day cannot trade a seat against a later day.
* The dashboard beyond login and a read-only list of runs (the party status view is still the `/party dashboard`
  command).
* Copying data from the old SQLite file into PostgreSQL (the bot used SQLite before; no import tool exists).
* The day dropdown shows at most 25 days (Discord's select limit).
