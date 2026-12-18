# FFLogs party check Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The party-end FFLogs check counts the expected players in a report (sure / unsure / not this party), tries PF characters last, withholds trust credit from absent no-shows, and players can run it on any group with `/fflogs test`.

**Architecture:** One additive migration (0035). `prog_queue` gains a report-players check between "found a report" and "score the members". PF seats carry a Lodestone-checked character. Test parties are real parties in a hidden per-server test run (`runs.is_test`), left out of every list, the minute loop's party steps, and trust/scores; a `fflogs_tests` row routes their result to the tester.

**Tech Stack:** Python 3.11+, discord.py, PostgreSQL via `bot/pg.py`, pytest (`uv run pytest -n 4`).

**Spec:** `docs/superpowers/specs/2026-12-18-fflogs-party-check-design.md`

## Global Constraints

- Schema only via `dashboard/server/app/migrations/0035_fflogs_party_check.sql`, additive; `REQUIRED_SCHEMA_VERSION = 35`.
- All SQL in `bot/db.py`. No FFLogs calls in interaction handlers (Lodestone check: one request, allowed).
- Config: `prog_party_sure_members` = 6, `prog_party_min_members` = 4 (`config.json` and `cfg.get` defaults).
- Player-facing text in Emi's tone; times ET first (`et_msg` / `et_plain`).
- Never one server's channels/roles in another; organizers' channel via `server_setting`/`find_channel`.
- Run the suite with `-n 4`; tests use `.env`.

## Review Focus

1. A test run leaking into a list players or organizers see (hub, dashboard, `/run` autocomplete, `/myschedule`, rating prompts, reminders, exports). Expect: never shown.
2. A party smaller than `prog_party_min_members` (3-person test). Expect: ends "no logs", never "sure".
3. A member's alt (not the signup character) is the one in the report. Expect: the member still counts once.
4. A PF character typed with a wrong world / not on the Lodestone. Expect: refused with a clear message, nothing stored.
5. Parties checked before this change (no `party_fflogs_members` rows). Expect: trust unchanged.

---

### Task 1: Migration and DB helpers

**Files:**
- Create: `dashboard/server/app/migrations/0035_fflogs_party_check.sql`
- Modify: `bot/db.py`
- Test: `tests/test_fflogs_party_db.py`

**Interfaces — Produces:**
- Columns: `runs.is_test INTEGER NOT NULL DEFAULT 0`; `party_pf.char_name, char_world, lodestone_id, char_by, char_utc` (TEXT, nullable); `party_fflogs.confidence TEXT CHECK (confidence IN ('sure','unsure'))`, `party_fflogs.expected_found INTEGER`, `party_fflogs.report_code TEXT`.
- Tables: `party_fflogs_members (party_id INTEGER REFERENCES parties(id) ON DELETE CASCADE, discord_id TEXT, in_log INTEGER NOT NULL, PRIMARY KEY (party_id, discord_id))`; `fflogs_tests (party_id INTEGER PRIMARY KEY REFERENCES parties(id) ON DELETE CASCADE, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, tester_id TEXT NOT NULL, scenario TEXT, created_utc TEXT NOT NULL, ended_utc TEXT)`.
- `DB.set_pf_character(pf_id, name, world, lodestone_id, by, now)`; `DB.set_party_fflogs(..., confidence=None, expected_found=None, report_code=None)` (new keyword args, existing callers unchanged); `DB.set_party_fflogs_members(party_id, {discord_id: bool})`; `DB.party_fflogs_members(party_id) -> {discord_id: bool}`; `DB.test_run(guild_id)` / `DB.create_test_run(guild_id, fight_id, now) -> run_id`; `DB.add_fflogs_test(party_id, guild_id, channel_id, tester_id, scenario, now)`, `DB.fflogs_test(party_id)`, `DB.open_fflogs_test(tester_id)`, `DB.end_fflogs_test(party_id, now)`, `DB.fflogs_tests_to_end(before)`.

- [ ] Step 1: tests — migration applies (`REQUIRED_SCHEMA_VERSION == 35`), each helper round-trips, `set_party_fflogs` without the new args leaves them NULL. Run `uv run pytest tests/test_fflogs_party_db.py -q -n0` → FAIL.
- [ ] Step 2: write the migration and helpers. `create_test_run` inserts a run named "🧪 FFLogs tests" (unique per guild; reuse if present, updating nothing), status `closed`, `is_test = 1`, no slots/days. Tests add their own slot per test (`DB.add_test_slot(run_id, start, minutes) -> slot_id`, slot_key `start` ET as `YYYY-MM-DDTHH:MM` plus `#<n>` if taken).
- [ ] Step 3: PASS; full suite green. Commit.

### Task 2: Confidence in the party search

**Files:** Modify `bot/prog_queue.py`, `config.json`; Test `tests/test_prog_queue.py`

**Interfaces — Produces:** `async prog_queue.report_players(ctx, code, encounters, start, end) -> set[(name_lower, world_lower)]` (players in the report's pulls of those encounters inside the window; one `PLAYER_META_QUERY % " server"` call); `prog_queue.expected_found(ctx, party_id, players) -> (count, {discord_id: bool})` (a member counts once if any of `ch.list_characters` matches; PF seats with a character count too).

- [ ] Step 1: tests (the `pulls` fixture patches `report_players` to return every character of the table by default, with `world` from `add_char`):
  - `test_a_report_with_too_few_expected_players_is_not_the_partys` — only 3 of the 8 in the report → the next candidate's report is tried; with none better, the party ends `no_logs`.
  - `test_four_or_five_expected_players_make_an_unsure_result` → `confidence == "unsure"`, `expected_found == 5`.
  - `test_six_expected_players_make_a_sure_result` → `"sure"`, `report_code == "REP"`, member rows `in_log` true for those found, false for the rest.
  - `test_a_member_found_through_an_alt_counts_once`.
  - `test_a_party_smaller_than_the_minimum_never_gets_a_result` (3 members).
  Run → FAIL.
- [ ] Step 2: in `_search_party`, after `_try` returns codes for a candidate, call `report_players` for each code; keep the codes whose count ≥ `prog_party_min_members`; if none, continue with the next candidate (log line with code and count). Store the winning code and count on the job's party (pass to `finalize_party` via `set_party_fflogs`). `finalize_party` computes `confidence` from the stored count (`sure` if ≥ `prog_party_sure_members`) and writes member rows. Keep the reached-checkpoint consensus rule (2 members) as is.
- [ ] Step 3: PASS; whole `tests/test_prog_queue.py` green (adjust existing tests only where they assumed 2 members suffice, with a note). Commit.

### Task 3: PF characters in the search order

**Files:** Modify `bot/prog_queue.py`; Test `tests/test_prog_queue.py`

- [ ] Step 1: test `test_a_pf_character_is_tried_after_members_and_alts` — no member has reports, the PF seat's character does → its report is found (`Logs.asked` ends with the PF name) and members are scored against it. Run → FAIL.
- [ ] Step 2: `_pf_candidates(ctx, party_id)` → dicts shaped like character rows (`id=None, name, world, fflogs_id=None, lodestone_id`) for seats with a character. `_try` skips `ch.refresh`, `_score` and `count_fflogs_find` when `char["id"] is None` (only `window_codes` runs). `_queue_search` also queues when only PF candidates exist (lead job uses the first member's character if any; with no member character the party is finalized as today; PF-only search needs a lead: use `character_id` NULL is not allowed, so a party with no member characters stays "no logs").
- [ ] Step 3: PASS, commit.

### Task 4: Notices

**Files:** Modify `bot/prog_queue.py` (`notice_text`, `post_notices`), `bot/fflogs_views.py` if the 📎 button needs the unsure case; Test `tests/test_prog_queue.py`

- [ ] Step 1: tests — sure notice has "(6 of 8 expected players in the log)"; unsure notice has "only 5 of 8 expected players are in the log" and "Add the right log link" and the 📎 button; a test party's notice is sent to the `fflogs_tests.channel_id` mentioning the tester, and a "🧪 Test" copy to the organizers' channel. FAIL.
- [ ] Step 2: implement. PASS, commit.

### Task 5: No-show rule in trust

**Files:** Modify `bot/db.py` (`trust_inputs` party query); Test `tests/test_trust.py`

- [ ] Step 1: tests — member with `in_log = 0` and an undismissed `late_noshow` holdback on that party gets no party credit; `in_log = 1` with the report still gets it; `in_log = 0` without a report still gets it; a party with no member rows unchanged. FAIL.
- [ ] Step 2: add to the query `AND NOT EXISTS (SELECT 1 FROM party_fflogs_members fm WHERE fm.party_id = p.id AND fm.discord_id = m.discord_id AND fm.in_log = 0 AND EXISTS (SELECT 1 FROM party_holdbacks h WHERE h.party_id = p.id AND h.target_id = m.discord_id AND h.reason = 'late_noshow' AND h.dismissed_utc IS NULL))`, and `AND NOT r.is_test`. PASS, commit.

### Task 6: PF character from the party thread

**Files:** Modify `bot/party_views.py`, `bot/app.py` (register the DynamicItem); Test `tests/test_party_threads.py`

**Interfaces — Produces:** `PartyPfButton` (`ppf:<party>`), `async party_views.set_pf_character(ctx, interaction, party_id, pf_id, text)`.

- [ ] Step 1: tests — a member sets "Name Surname@World" on a seat: Lodestone fake finds it → stored with `char_by`, thread line "🧾 <@id> set the PF <role> to Name Surname@World."; not found → "I couldn't find Name Surname on World on the Lodestone. Check the spelling and the world." nothing stored; a non-member is refused; a party with no PF seats answers "This party has no Party Finder seats. Ask an organizer to add one first (🚩 Ask for help)." FAIL.
- [ ] Step 2: button on the party message (only when the party has PF seats), modal with a seat select + text input; Lodestone via `ctx.lodestone` (check how character linking reaches `LodestoneClient` and reuse it). PASS, commit.

### Task 7: Hide test runs

**Files:** Modify `bot/db.py`, `dashboard/server/app/*.py` (the one `FROM runs` query), `bot/parties.py`; Test `tests/test_fflogs_test.py`

- [ ] Step 1: test `test_a_test_run_is_invisible` — with a test run holding an ended test party: `get_run(guild)` (newest), `guild_runs`, `open_runs`, `announced_runs`, `open_run_slot_ends`, `parties_to_auto_end`, rating-prompt queries, the previous-run query, `trust_inputs`, `play_counts`/`no_show_counts`, hub `organizer_runs` and the dashboard runs list leave it out. FAIL.
- [ ] Step 2: add `AND NOT is_test` (or the joined `r.is_test`) to every `runs` read that lists events or feeds the minute loop's party steps / scores; `get_run(guild, name)` by exact name also skips test runs. Read each of the 18 `FROM runs` sites and every query that joins parties for rating prompts, reminders, play time and scores; note each one decided in the ledger. PASS, commit.

### Task 8: `/fflogs test`

**Files:** Create `bot/fflogs_test.py`; Modify `bot/commands.py` (new `FFLogsGroup` with `test`), `bot/app.py` (minute loop: `fflogs_test.auto_end(ctx)`), `bot/prog_queue.py` (test notice routing from Task 4); Test `tests/test_fflogs_test.py`

**Interfaces — Produces:** `TestSetupView(ctx, user_id, guild_id, channel_id)`; `async fflogs_test.start(ctx, interaction)`; `fflogs_test.begin(ctx, view, now) -> party_id`; `fflogs_test.finish(ctx, party_id, now)`; `async fflogs_test.auto_end(ctx)`.

- [ ] Step 1: tests —
  - FFLogs disabled or no fight with an FFLogs block → "FFLogs checks are off right now." / "No fight has FFLogs data yet."
  - setup: fight select, your character (default main), member user select (≤7), per-member character (default main), PF "Name@World" modal checked on the Lodestone, scenario select; render lists all.
  - `begin`: creates the test run once per guild, a slot starting now (240 minutes), a confirmed party with members (roles from the members' signup roles or `dps`), signup characters set for the slot's day, PF seats with characters, `started_utc` = now, `fflogs_tests` row.
  - one open test per player: second `/fflogs test` → "You already have a test running. Press 🏁 We're done on it first."
  - `finish`: party `done` without `play_log` rows, `enqueue_party_end` queued, `fflogs_tests.ended_utc` set.
  - `auto_end` after 4 hours does `finish` and says so in the test's channel.
  - no rating prompt, no thread, no reminders for the test party.
  FAIL.
- [ ] Step 2: implement. Text: setup header "🧪 **FFLogs test**: set up who's playing, press **▶ Starting now** when you pull, and **🏁 We're done** when you stop. I'll look for the log about 15 minutes after." Result per Task 4. PASS, commit.

### Task 9: Docs

- [ ] Update `docs/feedback-and-scoring.md` (confidence, PF order, no-show rule), `docs/running-events.md` (🧾 PF player button, `/fflogs test`), README settings table (two config keys) and schema notes. Commit.

## Final checks

- `uv run pytest -q -n 4` → all pass.
- `grep -n "FROM runs" bot/db.py` — every site is in the Task 7 ledger list.
