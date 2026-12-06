# Party Threads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** One public thread per approved party, deleted `thread_cleanup_days` (default 2) after the party ends; the
rating window closes with it.

**Architecture:** `parties.thread_id` with a fallback to the slot's thread for parties posted before; a per-party
confirmation prompt table; one cleanup step in `reminder_loop`; a numeric per-guild setting.

**Tech Stack:** discord.py, PostgreSQL, pytest with fake channels (`tests/conftest.py`).

**Spec:** `docs/superpowers/specs/2026-12-06-party-threads-design.md`

## Global Constraints

- Migration `dashboard/server/app/migrations/0020_party_threads.sql`, additive; `REQUIRED_SCHEMA_VERSION = 20`.
- All SQL in `bot/db.py`. No duplicate column names in a row: `db.party()` exposes the slot's thread as
  `slot_thread_id`.
- `thread_cleanup_days`: `config.json`/`DEFAULTS` 2, applies to every guild; 0 = never; `/settings set` takes
  0–60.
- Missing channels/threads never crash; a failed delete is never retried forever.

## Review Focus

- A party posted before this change (no `thread_id`): help, rating, confirmations, links still use the slot thread.
- The slot editor creating a party after approval: it gets its own thread.
- A thread deleted by hand: cleanup marks it and moves on.
- Cleanup with N = 0: nothing is deleted, rating window stays `vote_window_hours`.
- A party never ended with the button: its end is the slot's end.

---

### Task 1: Schema and DB

**Files:** migration 0020, `bot/db.py`; Test: `tests/test_party_threads.py` (new)

**Produces:** `DB.set_party_thread(party_id, thread_id)`; `DB.party()` row has `thread_id` (party's own) and
`slot_thread_id`; `DB.guild_cleanup_days(guild_id, default)` / `DB.set_guild_cleanup_days(guild_id, days)`;
`DB.party_prompt(party_id)` / `DB.save_party_prompt(party_id, channel_id, message_id, now, reminded=False)`;
`DB.party_threads_due(before_by_guild)` and `DB.slot_threads_due(...)`-style queries returning candidates;
`DB.mark_party_thread_deleted(party_id, now)`, `DB.mark_slot_thread_deleted(slot_id, now)`.

- [ ] Tests: setting/reading a party thread, `party()` keeps both ids, cleanup days default and 0, prompt upsert.
- [ ] Implement, run `uv run pytest tests/test_party_threads.py -q`, commit.

### Task 2: A thread per party

**Files:** `bot/posting.py`, `bot/parties.py` (`thread_of`), `bot/confirmations.py`, `bot/party_views.py`,
`bot/party_edit.py`, `bot/slot_editor.py`, `bot/dashboard.py`, `bot/handlers.py` (approve reply); Tests:
`tests/test_party_threads.py`, existing `tests/test_approve.py`, `test_confirmations.py`, `test_votes.py` updated.

**Produces:** `parties.thread_id_of(party) -> str | None` (own, else slot's); `post_day_parties` creates one thread
per party named `<run> · <day> <HH:MM> · Party <n>`; `confirmations.thread_prompt(ctx, slot_id, ping=None,
reminder=False)` posts per party thread (only that party listed, only its members pinged) and in the slot thread for
legacy parties; `refresh_prompts` refreshes party prompts; reminders mark per party.

- [ ] Tests: approving a slot with two parties creates two threads, each with its party message and a prompt that
  names only its members; a legacy party (slot thread only) still gets help messages and prompts in the slot thread;
  the DM after confirming links the party thread.
- [ ] Implement, run the touched test files, commit.

### Task 3: Ratings per party, window follows the thread

**Files:** `bot/posting.py` (`post_rating_prompts`), `bot/parties.py` (`post_party_rating_prompt`), `bot/votes.py`
(`window_closes`, `time_reason`, `rating_open` take the run's cleanup days); Tests: `tests/test_party_threads.py`,
`tests/test_votes.py`.

- [ ] Tests: each party's rate button goes to its own thread; window closes at party end + N days (N = 2 → open at
  47 h, closed at 49 h); N = 0 → `vote_window_hours`.
- [ ] Implement, run, commit.

### Task 4: Cleanup and the setting

**Files:** `bot/threads_cleanup.py` (new), `bot/app.py` (`reminder_loop` step), `bot/commands.py` +
settings handler, `bot/config.py`; Tests: `tests/test_party_threads.py`.

**Produces:** `async cleanup_threads(ctx) -> int` (threads deleted).

- [ ] Tests: deleted after N days, not before; never with N = 0; a gone thread is marked; a Forbidden delete is
  marked and the organizers are told once; a slot thread waits for all its parties; `/settings set
  thread_cleanup_days:5` stores it and `/settings show` lists it.
- [ ] Implement, run, commit.

### Task 5: Docs and full suite

- [ ] `docs/running-events.md` (approval posts a thread per party; cleanup; rating window), README settings table,
  `docs/feedback-and-scoring.md` (rating window).
- [ ] `uv run pytest -q -rs`: 0 failed, 0 skipped. Commit.
