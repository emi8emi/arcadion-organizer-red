# Raid matchmaking bot

Organizer-run FFXIV raid events on Discord. Players sign up with their roles, prog checkpoint and the slots they
can play. Organizers watch a live heatmap, export each day's signups, run the solver (`../raid-solver/solve.py`),
import the draft, ask players to confirm, and approve it, which posts one thread per slot with the parties.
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
   `/draft approve` creates one thread per slot, so without the two thread permissions it can confirm a day
   but cannot post the parties. To remove swapped-out players from a thread it also needs **Manage Threads**.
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
| `DEBUG_COMMANDS` | `1` registers the organizer `/debug` testing commands |

**Deleted channels.** If a stored channel (parties, reminders, a slot thread) is deleted or the bot loses access to it,
nothing crashes: `/draft confirm` and `/draft approve` say so (approve still saves the approval, players see their
party under `/myschedule`), a swap tells the organizer to notify the leaver themselves, and `/settings show` marks the
setting with a warning. Export reminders for a dead reminder channel are logged once (not every minute) and stay due, so
they go out as soon as `/settings set` points at a working channel. A deleted slot thread stops its rating prompt after
one log line; players can still use `/rate`.

### Running in several servers

The bot works in any server it is invited to. Runs, the organizer role, the reminder channel and the parties
channel are all kept per server, and nothing from one server reaches another. To run it for several servers, leave
`GUILD_ID` empty and, in each new server, an admin (Manage Server) runs `/settings set` to pick the organizer role,
the reminder channel and the parties channel. Until the reminder channel is set, that server gets no export
reminders (they are sent once it is set). What is shared on purpose: a player's profile (roles, prog, timezone,
verified characters) follows them between servers, and every server writes to the same database. The dashboard is
still single-server: login and the run list use `DISCORD_GUILD_ID`. There is no allowlist: anyone who can invite
the bot can use it, so keep the bot private in the Discord developer portal if you do not want that.

**User panel.** `/settings set user_panel_channel:#channel` makes the bot post a message there and pin it. Its buttons
(Availability, Add character, Verify character, Remove character, My characters) do what `/availability` and
`/character add | verify | remove | list` do, privately to whoever presses them, and keep working after a restart.
Setting the channel again replaces the message, moving it deletes the old one, and `/settings clear` with
"User panel channel" deletes it. The bot needs View Channel and Send Messages there, plus Pin Messages (or Manage
Messages) to pin; it warns if it cannot. The message id is stored in migration `0004_user_panel.sql`.

## A run, start to finish

A run spans several days, but **each day has its own signup cutoff** (a fixed clock time, the day before by
default) and its own export, solve and import. Players cannot plan a whole week and their prog changes daily.
Nothing is solved automatically: at each cutoff the bot nags the organizers until `/draft export` is run.

| Step | Who | What |
| --- | --- | --- |
| 1 | organizer | `/run create` opens a private **guided form** with a live preview: **Basics** (name, fight, dates), tick the days of the range, **Times** (first and last slot start, slot length), **Cutoff** (time, days before, timezone), a per-day menu to change one day's window, slot length or exact cutoff, and **Announce** (channel, role to ping, message, when to open by itself). Nothing is saved until **Create event**, which stays disabled while the preview lists problems. `/run create` with a JSON file attached does the same from an [event spec](#event-spec-json); `/run spec` sends an existing event's spec back as a file. The result is a draft run with its slot grid and one cutoff per day (default: `cutoff_time` (`23:59`) `cutoff_days_before` (`1`) days earlier, so Monday closes Sunday 23:59). A day already past its cutoff when the run opens starts closed. Creating is refused if a cutoff is not before that day's first slot. |
| 2 | organizer | `/helper`: one panel to grant helpers, set the fight's helper role and flag players who need company (see below). |
| 3 | organizer | `/run edit` opens a private **panel** for an event (a picker first when several are live): pick a day, then **Open event** / **Close event**, **Close this day now**, **Change cutoff** (also reopens a closed day or event) and **Change days** (add dates or ranges, which copy the first day's times and the default cutoff; remove days, refused for a day that was exported or has parties; removed days drop their signups), **Edit details** (name, and the group size of an availability event) and **Delete event** (asks first; removes the days, signups, parties and their ratings; the announcement and party threads in Discord stay). Several events can be open at once. |
| 4 | players | `/availability`: pick roles (the **Roles** button opens a menu where you tick every role you can play; until you pick some the menu shows a red warning and the player is not placed in any party), prog checkpoint (shown prominently, since it changes), then a day and its slots. Each day shows when it closes; a closed day is read-only. The **Limits** button sets max per day, max per run and how many checkpoints lower they accept. `/limits` and `/myschedule` show the same. Roles, prog and limits stay editable while any day is open. |
| 5 | organizer | `/run status [day]`: each day's state (open, closed, exported) and cutoff, plus ticks per slot split into the seven roles (MT, OT, RG, SH, ML, RN, CS) with a marker where the role mix could fill a party. |
| 6 | bot | At a day's cutoff the bot posts in `reminder_channel_id` (pinging `organizer_role_id` if set) and repeats every `reminder_interval_minutes` (30) until that day is exported or its first slot has started. State is kept in the database, so a restart neither repeats nor forgets. With no channel configured the bot logs a warning and `/run create` says so. |
| 7 | organizer | `/draft export [day]`: the earliest closed day that is not exported yet. An open day is refused unless `force:true` (a forced early export does not stop the reminders). The bot attaches `<run>-<day>-signups.json` and saves it in `exports/`. `/run close [day]` closes a day now (no day: every remaining day) and `/run extend day new_cutoff` moves a cutoff. |
| 8 | whoever runs the solver | `python ../raid-solver/solve.py exports/<file>.json -o draft.json` (unchanged solver). |
| 9 | organizer | `/draft import [day]` with `draft.json`. Without `day` the bot finds the day by matching the draft's fingerprint to the exports. It replaces only that day's draft and refuses a stale file or a slot on another day. Nothing is posted to players yet. |
| 10 | organizer | `/draft approve [day]` marks that day's draft parties `confirmed` and posts them in `parties_channel_id`: one thread per slot, one message per party (members as mentions with their role, the target checkpoint, helper and "placed below their prog" marks, Discord timestamps). Refused if the day has no draft or is already approved. With no channel configured (or one the bot cannot find) the day is still confirmed and you are told, and players see their party under `/myschedule`. If some posts fail, running it again posts only what is missing. A confirmed day can no longer be replaced by an import. |
| 11 | players | When a slot ends, the bot (in its once-a-minute loop) posts once in that slot's thread a "Rate party N" button per party ("Did the party meet your expectations?"). See Expectation reports below. |

Carry-over between days is done by the bot, so the solver is unchanged: each player's `max_per_run` is reduced
by the parties they already have on earlier days of the same run (players with none left are left out of that
day's export with a warning), and "unmatched last time" looks at the previous day that has approved parties,
falling back to the previous run. Only **confirmed** parties count: if an earlier day still has an unapproved
draft, the export says its parties are not counted (and which `/draft approve` to run).

### Several events at once

A server can have any number of open events. `/availability`, `/limits` and the panel button ask the player which
event they mean when more than one is open (with one open event nothing changes); `/myschedule` lists every open
event. Organizer commands use the newest event by default, but when more than one event is live (draft or open) they ask
for the `name` option instead of guessing. A player who ticks overlapping slots in two events gets a "Double-booked"
warning in their availability view and `/myschedule`; nothing stops them, since the bot cannot know which one they
will play. One prog point per player is still shared by all events (per-fight prog is not built yet).

### Confirmations and the status dashboard

* **Before approval:** `/draft confirm [day]` posts one message per slot in the parties channel, pinging that slot's
  draft members, with **I'll be there** and **Can't make it** buttons. The message is edited as answers come in
  (✅ confirmed, ⏳ waiting, ❌ can't make it). Running it again pings only the people who have not answered and
  replaces the old message.
* **A DM after confirming:** the first time a player presses **I'll be there** for a slot, the bot DMs them their
  party number, role, the time (local to them) and, once the parties are approved, a link to the slot's thread.
  Before approval there is no thread yet, so the DM says so. Pressing the button again does not DM again, and a
  player with closed DMs is told so in the reply (they stay confirmed). Switch it off with `dm_on_confirm: false`.
* **Can't make it** asks for a reason, **unavailable at this slot** by default: it unticks that slot so the next
  `/draft export` leaves the player out of it. Other reasons: *unavailable the whole day* (unticks the day), *don't
  want this role or party* (ticks are kept; the organizers are told) and *other* (free text; unticks the slot). The
  bot says in the channel what happened, pinging the organizer role. To fix the party the organizer re-exports, runs
  the solver and runs `/draft import` as usual.
* **Confirmations live per slot and player, not per party**, so a new draft keeps them for everyone still seated in
  the same slot. A new import forgets declines and the rows of players who are no longer seated.
* **After approval:** the slot thread gets the same message for everyone who has not confirmed (nobody is pinged
  if all did). `confirm_reminder_hours` (default 3) before the slot, the minute loop pings the still-unconfirmed
  once more. A decline in the thread tells the organizers to swap the player out with **Edit composition**; a
  player swapped in is asked to confirm too.
* **`/party dashboard [day]`** (organizers, private): a day picker, an "only needing attention" filter and a party
  picker with a detail page (members and their confirmation, an **Open thread** link, **Nudge who hasn't answered**).
  A party needs attention when: a draft has a declined player; an approved party has a declined player, is not
  posted in a thread, has a thread the bot cannot open, has not-confirmed players within the reminder window, or
  has fewer than the full party. 🔴 urgent (approved party), 🟠 needs a decision, 🟡 informational.
* The solver is unchanged and knows nothing about confirmations, so a re-run may move someone who had confirmed.
  Their confirmation stays valid only if they land in the same slot.

### Helpers and pairing a player with them

`/helper` opens one private panel (like `/run edit`) for a fight: pick the fight, choose players to **make helpers**,
pick the fight's **helper role** (everyone holding that Discord role counts as a helper for it, per fight and
per server; this needs `MEMBERS_INTENT=1`, see Run it), remove a helper or a support need from the dropdown, or press
**Needs support…** to flag a player.

There is no skill rating yet, so "good player" is inferred: a helper, or anyone whose prog is above the flagged
player's (and who does not need support themselves). A flagged player is seated, by the solver, with that many of them
(1-4 in the form). *Preferred* is a soft rule (the solver tries its best); *Required* is hard (the player is left out
when it cannot be met). It is stored per fight (`support_needs`, `helper_roles`) and exported as `players[].needs_support`
and the helper flag, so the solver needs its matching `needs_support` support (see its README). Like helper grants,
none of it is snapshotted: change it, export again. The solver's `max_helpers_per_party` still applies, so needs above
it are met with higher-prog players.

### Scores

Each exported player carries `scores` (reliability, consistency, skill, each 0..1, 0.5 = neutral; `bot/scores.py`). Reliability is
provisional: (parties played + 1) / (parties played + no-shows + 2), where a no-show is a swap or removal with the reason
"Did not show up". Consistency and skill are neutral until the FFLogs scorer and a skill measurement feed them. **Scores are
left out of the fingerprint** on both sides, so a score change never makes a draft stale, while helper grants, the helper
role and support needs do. The solver turns reliability and consistency into soft costs (its CONFIG.md).

### Snapshots: a day's signups are frozen at its cutoff

Roles, prog and limits belong to the player, not to a day. Without a snapshot, a player editing their profile
for Wednesday after Monday's cutoff would change Monday's export and Monday's draft would be refused as stale.
So at each day's cutoff the bot saves a **snapshot** (`day_snapshots`) of every player who ticked a slot that
day: display name, roles, prog and their effective limits (defaults included).

* The once-a-minute loop takes due snapshots (cutoff passed, none yet), also when no reminder channel is set.
  closing a day or the event in `/run edit` takes the snapshot of each day it closes. A day nobody signed up for still gets the marker
  (`run_days.snapshot_utc`), so taking it again is a no-op. A snapshot is never overwritten.
* `/draft export`, `/draft import` and `/run status` take a missing snapshot of a closed day on the spot. It is
  flagged **late** (so is one the loop took more than 5 minutes after the cutoff, for example after downtime),
  and the export then warns: "Snapshot taken late: profile edits between the cutoff and now may be included."
* A day's export and import read its snapshot for name, roles, prog and limits; ticks stay live (they cannot
  change after the cutoff). The remaining per-run cap is the snapshot's `max_per_run` minus the parties the
  player has on earlier days at export time. A forced export of a still-open day has no snapshot and uses live
  data, and the whole-run export without `day` stays live.
* Changing a day's cutoff in `/run edit` drops its snapshot (the day reopens); a new one is taken at the new cutoff, and an
  earlier export of that day is stale by then.
* **Helper grants are not snapshotted.** Organizers grant helpers on purpose, so a `/helper grant` or `revoke`
  after the cutoff still changes the export and makes an older draft stale.
* Players see a line after changing roles, prog or limits when a day they signed up for is already frozen
  ("... saved at their cutoffs. This change applies from <first open day>."), and `/myschedule` lists the prog
  locked in for each such day. Days exported before this feature existed have no snapshot and stay live.

Config keys: `cutoff_time`, `cutoff_days_before`, `reminder_channel_id` (env `REMINDER_CHANNEL_ID`),
`reminder_interval_minutes`, `organizer_role_id`, `parties_channel_id` (env `PARTIES_CHANNEL_ID`),
`vote_window_hours` (72), `vote_expiry_days` (90), `vote_floor` (3), `feedback_weights`, `holdback_weights`, `holdback_min_reporters` (2), `holdback_suggest_reporters` (2), `demote_*`, `prog_*` (the lookups above), `export_votes` (false), `compat_min_parties` (3), `compat_prior` (2), `confirm_reminder_hours` (3), `dm_on_confirm` (true).

### Event spec (JSON)

Every event is one JSON document, version 1. The guided form builds it, `/run create` with a file reads it, `/run spec`
exports it, the dashboard can write it, and it is kept on the run (`runs.spec`, migration 0006). The shape is in
[`docs/event-spec.schema.json`](docs/event-spec.schema.json); `bot/events.py` `resolve` does the full check and lists
every problem at once.

```json
{
  "version": 1,
  "name": "UWU week 1",
  "content": "Ultima Weapon (Ultimate)",
  "first_start": "17:00",
  "last_start": "20:00",
  "slot_minutes": 90,
  "cutoff": {"time": "23:59", "days_before": 1},
  "cutoff_timezone": "America/Sao_Paulo",
  "days": [
    "2026-11-02",
    {"date": "2026-11-04", "first_start": "19:00", "last_start": "21:00", "slot_minutes": 120,
     "cutoff_at": "2026-11-03 18:00"}
  ],
  "announce": {"channel_id": "123", "ping_role_id": "456", "message": "Signups are open!",
               "open_at": "2026-11-01 12:00"}
}
```

* **Availability-only events (when2meet style, migration 0007):** `"mode": "availability"` (default `"roles"`) with an
  optional `"party_size"` (1 to 100, default 8) only collects who can make which slot. `content` is then optional.
  Players tick slots and nothing else (no roles, prog, limits or characters); there is no solver, draft, party or
  export reminder, and those commands refuse such an event. `/run status` lists how many people ticked each slot and
  how many full groups of `party_size` that makes; with `day` it names who is free. `party_size` is refused for
  `roles` events: a role party's size and role mix come from `party` in `config.json` (custom role lists per event
  are not built yet). Runs keep a placeholder fight so the schema stays unchanged.
* Only `name` and `days` are required (and `content` for `roles` events). `days` is a list (a date, or an object that can override
  `first_start`, `last_start`, `slot_minutes` and `cutoff_at` for that day) or a range `{"from", "to"}`. Pick any
  days: skip some, or spread them over weeks, up to `max_run_days`.
* A day's slot starts are `first_start`, then every `slot_minutes`, up to and including `last_start`. They no longer
  have to sit on the old 08:00 grid. Slot times are in the grid timezone (`timezone` in `config.json`);
  `cutoff_at`, `cutoff.time` and `open_at` are read in `cutoff_timezone` (default: the grid timezone).
* Unknown fields are refused, so a typo does not silently do nothing.
* `announce`: when the event opens (**Open event** in `/run edit`, or by itself at `open_at`) the bot posts the message in `channel_id`,
  pinging `ping_role_id`, with each day's cutoff, once. An `open_at` that cannot happen (every day
  is past its cutoff) leaves a draft and tells the reminder channel. The bot needs View Channel and Send
  Messages there, and Mention Roles to ping.
* **For the dashboard:** write this JSON, or call the same resolver (`bot/events.py` has no Discord dependency), and
  insert the run through `runs`, `run_days` and `slots` as `create_run` does, storing the spec in `runs.spec`.
  Runs made before 0006 have `spec` NULL; `spec_from_run` rebuilds one.

### Expectation reports: did anyone hold the party back?

Party feedback is no longer about liking a party. After a party ends the bot asks one question, and only
players who fell short of expectations are named. (The older 👍/👎 party ratings, tagged feedback and per-player votes stay in
the database for pair-compatibility work later, but nobody is asked for them and they are not exported unless
`export_votes` is true.)

* **Who can answer:** players in the same confirmed party of a slot that has ended, within `vote_window_hours` after
  the end. Press "Rate party N" in the slot's thread (the button id is unchanged), or use `/rate` if that message is lost.
* **How:** an ephemeral message "Did the party meet your expectations?" with **Yes, it did** (one tap) and **Not quite…**, a form: who (any member, yourself included), why (not ready / didn't know the fight, tired or not focused,
  late, left early or no-show, needed more helpers, caused a lot of early wipes, something else) and optional details.
  Naming a player again replaces your earlier report on them; one reason per submit. "No" removes your reports for the party.
* **Party result:** the same message has **We reached the target** / **We didn't reach the target**, saved apart from the
  held-back answer (migration 0015). The dashboard's party page shows the counts. Later FFLogs will record the real result.
* **Progress when FFLogs can't say (migration 0016):** the same message has an optional dropdown, "How far did the party
  get?" (the fight's checkpoints; with more than 25, the 25 around the target). The party's value is the **most common
  answer** (a tie goes to the lower checkpoint). It is labelled **mixed** (answers differ, not trusted), **single**
  or **agreed**, and always as players' claim until FFLogs can check it, so misuse shows up as a spread on the
  dashboard party page ("#4×2, #7×1"). `/feedback prog` marks FFLogs data older than `fflogs_stale_days` (3) as stale
  and then says the selection is unverified. FFLogs calls are recorded in `service_status`; when it keeps failing for
  `fflogs_alert_minutes` (60) the bot posts once in the **reminder channel** ("FFLogs has not been answering since…"),
  retries every `fflogs_probe_minutes` (10) and posts again when it answers. Only FFLogs-derived prog is ever
  marked as verified; a player's answer never overwrites it.
* **Automatic FFLogs lookups (`bot/prog_queue.py`, migration 0017):** a job queue, worked once a minute in its own loop
  (so a slow FFLogs never delays reminders). It needs `fflogs_client_id` / `fflogs_client_secret`; `prog_jobs_enabled`
  switches it off. Reached prog is stored in `prog_scores` and only goes up; the prog a player *selected* is never changed.
  * **New character** (after `/character verify`, and on every start for characters with no score for a fight, e.g. a
    new prog point file): the character's `prog_register_scan` (60, at most 100) newest reports are listed **once for
    every encounter** (about 1 API point per report, however many pulls they hold; each pull comes with its
    encounter, `lastPhase`, boss % and whether it was a kill). Per fight the bot then reads only the furthest pulls in
    detail (`bot/prog_lookup.py`): the kills if the character was in one (`prog_register_kill_pulls`, 5), otherwise the
    `prog_register_pulls` (30) furthest pulls of the highest phase (lowest boss % first). Pulls the character was not in
    are never scored, and if they were not in the kill the next best pulls are read instead. Archived reports are
    skipped. Pulls already stored are not downloaded twice. Each character is its own job, `prog_register_per_minute` (1)
    per minute, so a burst of registrations is spread out. Reached prog never changes the selected prog: the selection
    stays the player's max and is only lowered by the demotion rule. The solver export carries the reached checkpoint as
    `players[].scores.verified_prog` (null if unknown); the solver ignores it for now, and it is not part of the draft
    fingerprint.
  * **`/debug apicost <name> <world>`** (organizers, FFLogs configured): runs the registration lookup for any FFLogs character (registered with
    the bot or not) from scratch and reports the API points spent per request kind (from FFLogs'
    own `rateLimitData`), reports looked at and pulls scored per fight, and how many registrations fit in the hourly
    budget. It stores nothing. Run it on a few players (and when nothing else uses the same API client, as other
    users' points are counted too).
  * **`/debug apilist <name> <world> [sizes]`** (organizers): measures what listing the newest N reports (default 30, 60
    and 90) costs when every report carries its pulls of the fight (`fights(encounterID)` with `kill`, `lastPhase`,
    `fightPercentage`), and shows how many reports had pulls, the top phase and whether the fight was cleared. Stores nothing.
  * **Party ended** (button or end of the slot): each member's character is looked up `prog_party_delay_minutes` (15) later,
    reading only pulls inside the slot window (± `prog_window_margin_minutes`). No pulls yet: retried after 2 h and 12 h.
    The party's **furthest checkpoint** is the highest one at least two members reached in the window; once two members
    have logs the others are not waited for. It is shown on the dashboard party page next to the players' answers, with
    "⚠ players said more than FFLogs shows" when they overshoot (the misuse signal), and in `/feedback prog`.
  * FFLogs failing keeps the job queued and retried 10 minutes later; the outage notice above tells the organizers.
* **Storage (migration 0014):** `party_holdbacks` (one row per reporter, player and reason; kept when the party is
  deleted, with the reporter's name, which only the database holds) and `party_wrapups` (who answered, yes or no).
* **Organizers:** `/feedback summary` shows per player how many different players named them for each reason and
  whether they said so themselves. `/feedback player [player]` lists the reports with their notes, never the reporter,
  and lets you **Flag as needing support** (the organizer's decision; reports only suggest it) or **Dismiss** one that looks like misuse (it stops counting everywhere but stays on record; **Restore** undoes it).
  The `/run hub` overview adds "💡 Consider flagging <player> as needing support" when `holdback_suggest_reporters` (2)
  different players named them for not ready / needed more helpers / early wipes, or they said so themselves, and they are not flagged yet.
* **Scores (`bot/scores.py`):** reports lower the player's score towards the solver, only reports from *other* players
  count (a self-report never lowers your own score), only after `holdback_min_reporters` (2) different players, each by
  `holdback_weights[reason] * 0.1` fading linearly over `vote_expiry_days`: skill (not ready, needed helpers, early
  wipes; capped at -0.35), consistency (tired; -0.3) and reliability (late, left early, no-show; -0.3). Dismissed
  reports are ignored. Scores stay out of the draft fingerprint.

* **Temporary demotion (`votes.demoted_players`, used by the export):** a player is placed one checkpoint below the prog
  they chose when other players reported them for the mechanics (`demote_reasons`: not ready, early wipes) in one party
  (`demote_one_party_reporters`, 4 different players) or in several (`demote_multi_party_reporters` 2 in each of
  `demote_multi_party_count` 2 parties), for this fight. It lifts after `demote_recover_parties` (2) parties that ended
  after the last such report and got none, and dismissing the reports lifts it right away. Helpers are never demoted.
  The export warns which players were moved and why, and the changed prog makes an existing draft stale (re-export).
  Support (the organizer's flag, suggested from 2 reporters) is the first step; this is the second.
* **Seeing it:** `/run hub` lists players currently placed lower ("⬇ … clean parties 0/2"). `/feedback prog member` shows one
  player's **selected** prog, what **FFLogs** shows they reached per verified character (highest confirmed and latest run, from
  `/debug score`), the **expected** prog the solver uses and why, a ✅/⚠ check of the selection against FFLogs, their reports
  and support flag. `/debug score` only records the reached prog
  (`prog_scores`); it never changes the prog a player selected, so the two can be compared.

### Older ratings (kept, not asked for any more)

* **Who can rate:** players who were in the same confirmed party of a slot that has ended (its start plus
  `minutes`, or `actual_minutes` if the slot ended early), within `vote_window_hours` after the end.
* **Storage (migration 0005):** `party_ratings` is append-only (the latest row per voter and party is current);
  `party_feedback` has one row per player named. A player swapped out of a party takes their ratings and the
  feedback they gave or got for it with them. The old per-player `votes` table is no longer written, but its
  rows still count until they pass `vote_expiry_days`.
* **Into the solver (only when `export_votes` is true):** for each directed pair (voter, player) the bot adds up three things and exports one entry
  `{"from", "to", "vote": "like"|"dislike", "weight"}` (`weight` is left out when it is exactly 1, so data with
  only old votes exports exactly as before):
  1. an old per-player vote, +1 or -1;
  2. an **inferred** like or dislike: how much better (or worse) the voter rated the parties that had the
     player than the ones that did not, `(mean with - mean without) / 2` with 👍 = +1 and 👎 = -1, times
     `n / (n + compat_prior)` where `n` combines both sample sizes. It needs `compat_min_parties` (3) rated
     parties together and at least one without; someone who rates everything alike, or only ever plays with
     the same people, infers nothing;
  3. **tagged feedback**, a dislike of `feedback_weights[category]` that fades linearly to 0 over
     `vote_expiry_days`. Defaults: toxic 1.0, communication 0.5, late or no-show 0.2, performance 0,
     other 0 (lateness belongs to reliability and performance to skill scoring, so they count little or not at all
     here). Feedback that names nobody has no effect on the solver.

  The sign of the sum picks like or dislike; a like weighs at most 1 and a dislike at most 3. Everything is read as
  of the day's snapshot time, drops anything older than `vote_expiry_days`, and keeps only pairs where both
  players are in that export, so a rating cast after the cutoff never changes that day's export, fingerprint or
  import. The solver multiplies its `like` and `dislike` weights by each entry's `weight`.
  Inferred scores start weak and sharpen as ratings build up; "liked" also reflects how the fight went, which the
  bot cannot separate.
* **Organizers:** `/votes summary` still shows the older per-player votes.

**Privacy, honestly.** Players never see anyone's ratings, and organizers using the bot see aggregates and
anonymised notes only (a note's wording can still give its author away). But the exported signups file contains
raw `from`/`to` entries, including the inferred and tagged ones, because the solver reads them. Whoever holds an
export (it is also saved in `exports/` on the bot's machine) or runs the solver can see who rated whom. Hiding the
direction would need an aggregated pair format and a small solver change. That is left for you to decide.

## Party threads: ending, editing and swapping

Each approved party gets a message in its slot's thread with buttons that keep working after a restart.

* **Party ended** (any member, or an organizer): refused before the slot starts, asks for confirmation, then marks
  the party done, logs the minutes played for burnout tracking and posts the rating button. An organizer can end it
  for everyone or undo an ended party. When a slot's length runs out, the minute loop ends its parties
  automatically.
* **/run hub** (organizers): one private panel per event. Pick a day and a slot; the overview shows each day's
  state and cutoff, every slot with who ticked (role counts, how many full parties the role mix could make),
  approved and draft parties, and the next step. **Who signed up** lists the slot's players by prog with roles,
  helper (⭐) and support-need (🆘) marks, and flags players missing roles or prog. Buttons open **Edit parties**
  (the slot editor, even when the slot has no party), **Dashboard**, **Helpers** and **Edit event**.
* **Change notices**: a player taken out of a party is DMed first (with the *Why was I swapped?* button); if their DMs are closed the notice goes to the parties channel instead, and the organizer is told which players that happened to.
* **Request help**: every party message has a 🚩 *Request help* button (players in the party and organizers). It asks for
  an optional note, flags the party (🚩 line on the party message, a line in `/run hub`, an urgent issue on the
  dashboard) and pings the fight's helper role in the thread, or the organizer role when no helper role is set.
  Pressing it again (now *Help received*) clears the flag. In the slot editor, **Role…** chooses the role a player
  sits for the next swap or add (automatic by default).
* **Helpers in parties**: the slot editor marks seated helpers (⭐) and players who need support (🆘 and the number),
  and the hub and editor warn when a player who needs support has fewer helpers or higher-prog players in their
  party than flagged (a warning for required needs, a note for preferred ones). `/helper` warns about granted
  helpers who lack the helper role and counts role holders who were not granted by hand.
* **Manual parties**: in the slot editor, **New party…** creates an empty approved party in any slot (it is posted
  to the slot's thread) and **Delete a party** removes any approved party: an empty one at once, one with players after you give a reason (they are taken out with the usual notice, and the notice's button keeps working after the party is gone). Fill a new party with *Add a player*.
  **Filter players…** narrows the pickers by role, prog range and party (the party filter applies to the lists of seated players), and can list everyone who signed up for the event
  instead of only who ticked the slot.
* **Edit composition** (organizers): opens a slot editor showing every party of the slot and the standby list.
  Pick an action, the player and the target, press **Stage**; nothing changes until **Apply**. Actions: swap a
  player for another, change a role, move a player to another party of the slot (it needs a free seat; use trade
  when both are full), trade two players between parties, take a player out (the party is left short and flagged),
  add a player to a short party, and add or remove a **Party Finder** seat. **Undo** drops the last staged edit.
  Swaps and removals need a reason (did not show up, can't make it, role or prog did not fit, other). Replacements
  come from the standby list, but any Discord member can be chosen. The editor warns when the replacement has not
  signed up, does not list the role, has a prog below the party's target, did not tick the slot, is in another
  party of that slot, or would go over their daily or per-run limit; **Apply anyway** forces it. Errors (a full
  party, the same player seated twice) always block. Everything staged is applied in one transaction, with one
  thread message and one parties-channel notice per player who left the slot, who also gets a **Why was I
  swapped?** button. Players moved inside the slot are not told they left. Players who join are asked to confirm.
  The old export JSON and `/party import` go through the same code (`bot/party_edit.py`).
* **Short parties and Party Finder**: a party with fewer than 8 seats is flagged (`⚠ Short by N`) in the
  confirmation prompt and the status dashboard. Party Finder players are not Discord members, so they are stored as
  seats (`party_pf`: role, optional name, who added them) that count as filled and show in the prompt and dashboard.
* Edits are allowed until the slot closes. `/draft approve` stores the parties exactly as the solver made them
  (`party_originals`) and every later change goes into `party_changes`, so manual edits can be compared with the
  solver's output later (the aim is that most changes end up being just no-shows).

## Characters

Players link verified FFXIV characters (alts allowed, up to 8): `/character add` gives a one-time code to put in
the Lodestone profile, `/character verify` reads the profile and finishes the link, `/character list` and
`/character remove` manage them. The Lodestone id is the identity, so a rename or world transfer does not break the
link. After verification the bot looks the character up on FFLogs and keeps name and world current. A player with
several characters picks which one they bring for each day when signing up, and the choice is frozen in that day's
snapshot. Lodestone has no API, so this reads the public pages and is the fragile part (`bot/lodestone.py`); the
region is `lodestone_region` in `config.json`.

## Prog points and FFLogs scoring

A fight's checkpoints live in `prog_points/<SHORT>.json` (written by the prog point editor) and the bot syncs them
into the database on every start, moving stored numbers (players' prog, snapshots, party targets, scorer results) to
the new numbering by phase and name. Every fight gets a final `Clear` point automatically. The scorer reads a
player's FFLogs reports, works out which prog points they reached and stores the highest. Points tagged `cleanup`
have two modes: `normal` ignores the tag, `consistent` only counts a cleanup point reached in enough of the recent
pulls (3 of 5 unless the file says otherwise). Setting `DEBUG_COMMANDS=1` adds the organizer testing commands
`/debug score` (run the scorer for a member and store the highest prog they reached; their selected prog is not changed), `/debug setprog`, `/debug sync_checkpoints` (re-read
the file now) and `/debug complete` (mark approved slots as ended so voting can start).

## Commands

| Who | Command |
| --- | --- |
| players | `/availability` (roles, prog, slots), `/limits`, `/myschedule`, `/rate`, `/character add \| verify \| list \| remove` |
| organizers | `/run create \| edit \| spec \| status`, `/helper`, `/draft export \| import \| confirm \| approve`, `/party import \| dashboard`, `/feedback summary \| player`, `/votes summary`, `/settings show \| set \| clear` (incl. the user panel channel) |
| organizers (needs `DEBUG_COMMANDS=1`) | `/debug complete \| setprog \| score \| sync_checkpoints` |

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

## Layout

```
bot/                       the Discord bot (python -m bot)
  app.py, commands.py      client, command sync, slash command registration
  handlers.py              command logic without Discord decorators (what the tests call)
  views.py                 /availability menu and modals          party_views.py     party thread buttons
  confirm_views.py         Confirm / Can't make it buttons        dashboard.py       /party dashboard view
  db.py, pg.py             database layer and the psycopg wrapper (`?` placeholders, rows, transactions)
  grid.py                  slot grid (America/New_York, DST safe)  solver_io.py       export, import, fingerprint
  snapshots.py, reminders.py, confirmations.py, votes.py, parties.py, posting.py, heatmap.py, services.py
  characters.py, character_handlers.py, lodestone.py, fflogs.py    characters and FFLogs lookups
  progscore.py, progpoints.py, prog_scorer.py, fflogs_api.py       prog points and the scorer
  seed.py                  fake test players (python -m bot.seed)
dashboard/
  server/app/              FastAPI app: login (Discord OAuth), /api/runs, db.py (pool), migrate.py
  server/app/migrations/   THE SCHEMA: 0001_baseline.sql, 0002_..., one file per change
  server/tests/            tests for the migration runner
  web/                     Svelte app (login page and run list; no package.json yet)
prog_points/               prog point files, one per fight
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

Each test gets its own schema with the dashboard's migrations applied, so tests cannot see each other's data and
nothing is left behind; the whole suite takes about half a minute because of that. The suite covers the grid
(including both DST-change days), the database layer and its Postgres wrapper, the export and fingerprint, draft
import and its refusals, confirmations, party actions and swaps, the heatmap, characters, prog scoring, and every
command handler and menu callback using fake Discord interactions, plus the dashboard's migration runner
(`dashboard/server/tests`). One test runs the real `solve.py` and imports its output (skipped if `../raid-solver`
is missing). No test connects to Discord.

## What is not built yet

* The bot and the database must be run close together, because database calls block the event loop (see the warning
  at the top).
* Helper pairings: `helper_seeds` exists but nothing uses it.
* A way to set `actual_minutes` when a slot ends early (the votes and auto-end already honour it when set).
* The plain-text "why wasn't I matched" message to players (the solver's reasons are stored in `draft_notes` and
  shown to organizers on import).
* Automatic solving at the cutoff. Each day is solved on its own, so a day cannot trade a seat against a later day.
* The dashboard beyond login and a read-only list of runs (the party status view is still the `/party dashboard`
  command), and the dashboard's `package.json`.
* Copying data from the old SQLite file into PostgreSQL (the bot used SQLite before; no import tool exists).
* The day dropdown shows at most 25 days (Discord's select limit).
