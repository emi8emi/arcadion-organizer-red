# Event lifecycle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:**
- Announcements become the place players sign up from, and always tell the truth.
- Organizers can undo closes and cancels.
- Events finish by themselves.
- History is kept.
- `/myschedule` shows cards.
- Players are asked for their timezone once.

**Architecture:**
- **Phases are worked out, not stored** (`services.event_phase`).
- **New columns:** a planned cutoff per day, cancel fields, a card hash and a timezone-asked mark, plus an action log table (migration 0028).
- **The card:** a new module `bot/announce_card.py` renders the announcement from the database and edits it only when it changed. Every Discord refusal goes through `bot/retries.py`.

**Tech Stack:** discord.py, PostgreSQL (psycopg via `bot/pg.py`), pytest with the existing fakes (`tests/conftest.py`, `tests/test_panel.py`'s `FakeChannel`/`FakeMessage`, `tests/test_retries.py`'s `forbidden()`).

**Spec:** `docs/superpowers/specs/2026-12-11-event-lifecycle-design.md`

## Global Constraints

- **Schema:** additive migration `dashboard/server/app/migrations/0028_event_lifecycle.sql`, and `REQUIRED_SCHEMA_VERSION = 28` in `bot/db.py` in the same task.
- **SQL location:** all SQL lives in `bot/db.py`, with `?` placeholders.
- **Timestamps:** UTC ISO-8601 TEXT via `iso()`.
- **Discord time limit:** handlers answer within 3 s. Card edits run after the interaction reply.
- **Missing permissions:** every Discord send or edit added here catches `discord.Forbidden` through `retries.add_if_forbidden(ctx, error, kind, key, guild_id=..., channel_id=..., what=..., payload=...)`, and registers a runner with `@retries.runner(kind)`.
- **Missing channels never crash:** use `find_channel()` / catch `NotFound`.
- **Text:** player-facing text in Emi's tone.

  The cancel notice is exactly:

  > This event was cancelled. You can still play this party if you want to, and you can still press Help if something comes up, but an organizer might not be around to help.

  The auto-close note is exactly: "**{name}** closed by itself; its last slot ended."
- **Config:** `cancel_undo_minutes: 15` goes in `bot/config.py` defaults (README settings table too).
- **Docs:** `docs/running-events.md` is updated in the task that changes each behaviour.
- **Tests:** written first and watched failing. Run one file with `uv run pytest tests/<file>.py -q -n0`, and the whole suite with `uv run pytest -q`.

## Review Focus

1. **Reopen after an export or snapshot:** exported days must stay closed, and snapshots of reopened days must be cleared, or a stale snapshot is exported later.
2. **Cancel while a party on a cancelled day starts inside the 15 minutes:** the undo window must end at that start, and notices must never go to a party that has ended.
3. **A card edit refused, then the event changes again before the retry:** the retry must post the *current* card, and exactly one pending retry per event may exist.
4. **Old announcements** (posted before this change, no `card_hash`, no buttons) get buttons on the first refresh. A deleted announcement message clears `announce_message_id` and never raises.
5. **Timezone change with ticks on closed days:** only ticks on days still taking signups are listed for checking. Ticks are never moved.

---

### Task 1: Storage and the action log

**Files:**
- Create: `dashboard/server/app/migrations/0028_event_lifecycle.sql`
- Modify: `bot/db.py` (`REQUIRED_SCHEMA_VERSION`, `create_run`, `add_days`, `set_cutoff`, new methods)
- Test: `tests/test_event_lifecycle.py` (new)

**Interfaces:**
- Produces, on `DB`:
  - `set_cutoff(run_id, day, cutoff_utc, *, reset_export=False, planned=False)`. With `planned=True`, it also sets `planned_cutoff_utc`.
  - `create_run` and `add_days` set `planned_cutoff_utc` equal to each day's cutoff.
  - `set_day_cancelled(run_id, day, when)` (`when` None clears).
  - `set_run_cancel(run_id, cancelled_utc, cancelled_by, undo_until)` and `clear_run_cancel(run_id)` (clears all four run cancel fields and every day's `cancelled_utc`).
  - `cancel_notices_due(now) -> [run rows]`: cancelled, `cancel_undo_until_utc <= now`, `cancel_notice_utc IS NULL`.
  - `set_cancel_notice(run_id, when)`.
  - `set_card_hash(run_id, h)`.
  - `mark_tz_asked(discord_id, now)`.
  - `log_run(run_id, actor_id, action, now, detail=None)`.
  - `run_log(run_id, limit=5) -> [rows newest first]`.
- Migration columns, per spec "Storage":
  - `run_days.planned_cutoff_utc` (backfilled `= cutoff_utc`), `run_days.cancelled_utc`;
  - `runs.cancelled_utc`, `runs.cancelled_by`, `runs.cancel_undo_until_utc`, `runs.cancel_notice_utc`, `runs.card_hash`;
  - `players.tz_asked_utc`;
  - table `run_log`.

- [ ] **Step 1: Write the failing tests**
  - `test_planned_cutoff_is_set_on_create_and_kept_when_closing`: after `make_run`, every day has `planned_cutoff_utc == cutoff_utc`. After `set_cutoff(..., now)`, planned is unchanged. After `set_cutoff(..., x, planned=True)`, both equal `x`.
  - `test_added_days_get_a_planned_cutoff`.
  - `test_cancel_fields_set_and_clear`: `set_run_cancel` + `set_day_cancelled`, then `clear_run_cancel`, leaves every cancel field and day mark None.
  - `test_cancel_notices_due_only_after_the_window_and_once`.
  - `test_run_log_newest_first_and_limited`: 7 entries, `run_log(id)` returns 5, newest first, and `actor_id` None is kept.
- [ ] **Step 2: Run them.** Expected: FAIL, because the columns and methods don't exist.
- [ ] **Step 3: Write the migration and the methods.** Bump `REQUIRED_SCHEMA_VERSION` to 28.
- [ ] **Step 4: Run the file, plus `tests/test_run_edit.py`.** Expected: PASS.
- [ ] **Step 5: Commit** "Event lifecycle: storage (planned cutoffs, cancel fields, card hash, run log)".

### Task 2: Phases and who sees which event

**Files:**
- Modify: `bot/services.py`, `bot/handlers.py` (line ~77 picker, `myschedule` run choice), `bot/run_edit.py` (`start`)
- Test: `tests/test_event_lifecycle.py`

**Interfaces:**
- Consumes: Task 1 columns.
- Produces, in `services.py`:
  - `run_last_slot_end(ctx, run) -> datetime | None` (max `start_utc + minutes` over the run's slots);
  - `event_phase(ctx, run) -> "draft"|"open"|"closed"|"finished"|"cancelled"`;
  - `cancel_undoable(ctx, run) -> bool`;
  - `organizer_runs(ctx, guild_id) -> [runs]` (phases draft/open/closed, plus cancelled while undoable; replaces both `ctx.db.live_runs` call sites);
  - `schedule_runs(ctx, guild_id) -> [runs]` (open or closed phase; if none, `[newest run]` when one exists).

- [ ] **Step 1: Write the failing tests**
  - `test_phase_moves_from_open_to_closed_to_finished`, using `clock`.
  - `test_a_cancelled_event_is_cancelled_whatever_its_slots`.
  - `test_organizer_pickers_hide_finished_and_expired_cancels`.
  - `test_myschedule_keeps_a_closed_event_until_it_finishes`.
- [ ] **Step 2: Run.** Expected: FAIL (`AttributeError` on `services.event_phase`).
- [ ] **Step 3: Implement.** Replace the two `live_runs` uses with `organizer_runs`. `myschedule` uses `schedule_runs` (output unchanged until Task 7).
- [ ] **Step 4: Run the file, plus `tests/test_run_edit.py` and `tests/test_handlers*.py`.** Expected: PASS.
- [ ] **Step 5: Commit** "Event lifecycle: worked-out phases for pickers and /myschedule".

### Task 3: Close with confirmation, Reopen event, Reopen day

**Files:**
- Modify: `bot/run_edit.py`
- Test: `tests/test_run_edit.py`

**Interfaces:**
- Consumes: `set_cutoff(..., planned=)`, `log_run`, `event_phase`.
- Produces:
  - `close_event(ctx, run, actor_id=None)` and `close_day(ctx, run, row, actor_id=None)`: as today, plus `log_run(..., "close" | "close_day", detail={"day": ...})`.
  - `reopen_event(ctx, run, actor_id) -> str`.
  - `reopen_day(ctx, run, row, actor_id) -> str`.
  - `can_reopen_day(ctx, run, row) -> bool`: `cutoff_utc < planned_cutoff_utc`, planned cutoff after now, not exported, not cancelled, phase open or closed.
  - `move_cutoff` sets `planned=True`, logs `"change_cutoff"`, and is refused for phases finished/cancelled ("This event is over; its cutoffs can't change.").
  - `change_days` logs `"change_days"`.
  - Generic `ConfirmView(owner, text, yes_label, action)`, where `action(ctx, run) -> str`, replacing `ConfirmDeleteView`.
  - In `RunEditView`:
    - the toggle reads Open event / Close event / Reopen event (enabled in phase closed) / Event finished (disabled);
    - a new `reopen_day_button` ("Reopen this day", row 1) is shown enabled only when `can_reopen_day`;
    - Close event and Close this day go through `ConfirmView`.
- Reopen rules: as in the spec's "Close and reopen" section. The refusal text when no day qualifies: "No day can reopen: every day is past its planned cutoff, exported or cancelled. Use Change cutoff for a day you want back."

- [ ] **Step 1: Write the failing tests**
  - `test_close_event_asks_first`: the toggle shows the confirm text, the status is still open, then "Yes" closes it.
  - `test_reopen_event_restores_planned_cutoffs`: a 3-day run with per-day cutoffs; the clock sits between day 1's and day 2's planned cutoffs; close, then reopen. Day 1 stays closed, days 2–3 get their planned cutoffs back, status is open, and snapshots of days 2–3 are cleared.
  - `test_reopen_refused_when_nothing_qualifies`.
  - `test_exported_day_stays_closed_on_reopen`.
  - `test_reopen_day_only_for_a_day_closed_early`.
  - `test_change_cutoff_sets_the_planned_cutoff_and_is_refused_once_finished`.
  - `test_close_and_reopen_are_logged`.
  - Update `test_open_and_close_event_from_the_panel` for the confirm step.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `tests/test_run_edit.py`.** Expected: PASS.
- [ ] **Step 5: Update `docs/running-events.md`** row 3 (panel buttons, confirm, Reopen).
- [ ] **Step 6: Commit** "Event lifecycle: confirm closing, reopen events and days".

### Task 4: Auto-close note and log

**Files:**
- Modify: `bot/run_edit.py` (`close_finished` becomes `async`), `bot/app.py` (`await close_finished(...)`)
- Test: `tests/test_run_edit.py`

**Interfaces:**
- Consumes: `log_run`, `retries.add_if_forbidden`, `find_channel`, `server_setting(ctx, guild_id, "reminder_channel_id")`.
- Produces:
  - `async close_finished(ctx) -> [run_id]`: as today, plus `log_run(id, None, "auto_close", now)`, plus the note.
  - The note's channel send, when refused: `retries.add_if_forbidden(..., kind="organizer_note", key=f"autoclose:{run_id}", payload={"text": note})`.
  - `@retries.runner("organizer_note")`: re-sends `payload["text"]` to the current reminder channel. It returns None when there is no channel.

- [ ] **Step 1: Write the failing tests**
  - Update the three existing `close_finished` tests to `run_async`.
  - `test_auto_close_tells_the_reminder_channel`: the reminder channel's `sent` holds the exact note.
  - `test_auto_close_note_is_retried_when_refused`: `retries` has a row of kind `organizer_note`.
  - `test_auto_close_without_a_reminder_channel_still_closes`.
  - `test_auto_close_is_logged_as_the_bot`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Docs:** add the note to the auto-close sentence, and `organizer_note` to "Missing permissions → What is retried".
- [ ] **Step 6: Commit** "Event lifecycle: auto-close tells organizers and is logged".

### Task 5: Cancel, Undo cancel, notices; Delete to /debug

**Files:**
- Modify: `bot/run_edit.py`, `bot/config.py`, `bot/db.py` (queries below), `bot/handlers.py` (draft export/import/approve refusals, `/run status` log lines), `bot/confirmations.py` (skip cancelled days), `bot/commands.py` (`/debug delete_event`), `bot/app.py` (minute-loop step)
- Test: `tests/test_event_lifecycle.py`, `tests/test_run_edit.py`

**Interfaces:**
- Consumes: Task 1 cancel methods, `event_phase`, `cancel_undoable`, `reopen` restore logic from Task 3 (factor it as `_restore_cutoffs(ctx, run, days) -> [day]`).
- Produces:
  - `cancel_event(ctx, run, actor_id) -> (ok, text)` and `undo_cancel(ctx, run, actor_id) -> (ok, text)`. Rules: the spec's "Cancel" section. A day is played when `ctx.db.first_slot_start(run_id, day) <= now`.
  - `async send_cancel_notices(ctx) -> int`:
    - for each `cancel_notices_due(now)`: every party with status `confirmed` on a cancelled day whose thread exists gets the exact notice;
    - parties with status `done` are skipped;
    - Forbidden goes to `add_if_forbidden(kind="cancel_notice", key=str(party_id), payload={"party_id": ...})`;
    - the runner returns None if the party is `done` or gone;
    - then `set_cancel_notice`.
  - Panel: a "Cancel event" button (row 3, replacing Delete), going through `ConfirmView`. While undoable, the toggle becomes "Undo cancel". The cancel reply has the same Undo button (a `ConfirmView`-style one-button view calling `undo_cancel`).
  - `/debug delete_event name`: today's `delete_event` behind today's confirm text (`ConfirmView`).
  - Cancelled days:
    - `snapshot_candidates` and the export-reminder query add `AND d.cancelled_utc IS NULL`;
    - `send_confirmation_reminders` skips slots on cancelled days;
    - `draft_export`, `draft_import` and `draft_approve` refuse a cancelled day with "{day} was cancelled.".
  - `/run status` ends with "Recent changes:" and `run_log(id)` lines, formatted `"<t:{ts}:f> — <@actor> {action words}"` or `"— the bot …"`.

- [ ] **Step 1: Write the failing tests**
  - `test_cancel_keeps_played_days_and_cancels_the_rest`.
  - `test_cancel_refused_when_every_day_started`.
  - `test_undo_window_ends_at_the_first_cancelled_party_start`.
  - `test_undo_cancel_restores_the_event`.
  - `test_cancel_notice_after_the_window_only_to_parties_not_ended`.
  - `test_cancel_notice_never_sent_after_undo`.
  - `test_cancel_notice_retried_when_refused`.
  - `test_cancelled_day_refused_by_export_and_approve`.
  - `test_no_confirmation_reminders_on_cancelled_days`.
  - `test_panel_has_cancel_not_delete`.
  - `test_debug_delete_event_still_deletes`.
  - `test_run_status_shows_recent_changes`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** Add `cancel_undo_minutes: 15` to the config defaults. Add the minute-loop step `await send_cancel_notices(self.ctx)` in its own try/except.
- [ ] **Step 4: Run both files, plus `tests/test_approve.py` and `tests/test_confirm*.py`.** Expected: PASS.
- [ ] **Step 5: Docs:**
  - `running-events.md`: row 3 (Cancel, Undo, Delete moved to /debug), the cancel behaviour, "What is retried" (`cancel_notice`);
  - README settings table: `cancel_undo_minutes`.
- [ ] **Step 6: Commit** "Event lifecycle: cancel with undo and thread notices; delete is debug-only".

### Task 6: The announcement card and its buttons

**Files:**
- Create: `bot/announce_card.py`
- Modify: `bot/openings.py` (post through `render_card`, store hash), `bot/app.py` (register `AnnounceButton`, minute-loop step), `bot/run_edit.py` panel callbacks and `bot/handlers.py` `draft_approve` (await `refresh_card` after replying)
- Test: `tests/test_announce_card.py` (new); update `tests/test_events.py` announce assertions

**Interfaces:**
- Consumes: `event_phase`, `day_state`, `day_accepts_signups`, `retries`, `set_card_hash`, `set_announce_message`.
- Produces:
  - `render_card(ctx, run) -> (content, embed, view | None)`, replacing `openings.announcement`.
    - Title: `"{name} — signups are open!"`, `"— signups closed"`, `"— finished"` or `"— cancelled"`.
    - One field per day. Values:
      - open: `closes <t:..:f>\n(<t:..:R>)`;
      - `closed`;
      - `cancelled`;
      - `parties posted`, when the day has confirmed parties.
    - Description: the organizer text plus "➜ Press **📅 Sign up** below." while any day takes signups.
    - View: Sign up if any day takes signups; My schedule unless the phase is finished/cancelled; None when neither.
    - The lyric footer is unchanged.
  - `card_hash(content, embed, view) -> str`: sha256 of JSON with `content`, `embed.to_dict()` and button custom ids. The lyric footer is left out, so the hash doesn't change each refresh.
  - `async refresh_card(ctx, run) -> bool`: per the spec "The announcement".
    - Channel: `spec["announce"]["channel_id"]`.
    - Forbidden: `add_if_forbidden(kind="announce_edit", key=str(run_id), payload={"run_id": id})`.
    - NotFound: `set_announce_message(id, None)`.
  - `@retries.runner("announce_edit")` calls `refresh_card` with the current run.
  - `async refresh_due_cards(ctx) -> int`: every run with `announce_message_id` whose phase is open, closed or undoable-cancelled, or which went finished/cancelled after its last hash (i.e. the rendered hash differs).
  - `class AnnounceButton(DynamicItem, template=r"ann:(?P<action>signup|sched):(?P<run>[0-9]+)")`:
    - signup calls `handlers.availability(ctx, it, run_id=...)`;
    - sched calls `handlers.myschedule(ctx, it, run_id=...)`;
    - both answer "This event is gone." for a deleted run.
  - `handlers.availability(ctx, interaction, timezone=None, run_id=None)` and `handlers.myschedule(ctx, interaction, run_id=None)` skip the event choice when `run_id` is given.

- [ ] **Step 1: Write the failing tests** (`FakeChannel`/`FakeMessage` from `tests/test_panel.py`)
  - `test_opening_posts_buttons_and_stores_the_hash`.
  - `test_card_follows_close_reopen_cancel_and_finish`.
  - `test_unchanged_card_is_not_edited`.
  - `test_refused_edit_is_retried_with_the_current_card`: blocked, then change the event, then unblock and `run_due`; the edited card shows the latest state, and there's one retry row.
  - `test_deleted_announcement_clears_the_message_id`.
  - `test_old_announcement_gets_buttons_on_refresh`.
  - `test_sign_up_button_opens_that_event_without_a_picker`: two open events.
  - `test_parties_posted_after_approve`.
- [ ] **Step 2: Run.** Expected: FAIL (no module `bot.announce_card`).
- [ ] **Step 3: Implement.** Call `refresh_card` after the panel actions (open, close, reopen, close day, reopen day, change cutoff, change days, cancel, undo) and after `draft_approve` posts. Add the minute-loop step `refresh_due_cards`.
- [ ] **Step 4: Run the new file, plus `tests/test_events.py` (update its card title/description assertions), `tests/test_run_edit.py` and `tests/test_approve.py`.** Expected: PASS.
- [ ] **Step 5: Docs:** the announcement row in `running-events.md`, and `announce_edit` in "What is retried".
- [ ] **Step 6: Commit** "Event lifecycle: a self-updating announcement with Sign up and My schedule".

### Task 7: /myschedule as cards

**Files:**
- Modify: `bot/handlers.py` (`schedule_lines` becomes `schedule_card`)
- Test: `tests/test_myschedule.py` (new); move existing `/myschedule` assertions there and update them

**Interfaces:**
- Consumes: `schedule_runs`, `event_phase`, `day_state`, `double_bookings`, `player_parties`, `chosen_character`, `ticked_keys`.
- Produces:
  - `schedule_card(ctx, run, uid) -> discord.Embed` (colour `openings.ANNOUNCE_COLOR`).
    - Title: `"{name} · {phase words}"`, where the phase words are "signups open", "signups closed", "finished" or "cancelled".
    - Description: the "You:" line (roles, prog, limits; left out for availability mode), the locked-prog lines, and the double-booking lines.
    - One field per day the player ticked or plays.
      - Name: `"📅 {day_label}"`, plus a state word:
        - `closes <t:..:R>` while open;
        - `closed`;
        - `a draft is with the organizers`;
        - `parties posted`;
        - `cancelled`.
      - Value: the party line first (`"✅ <t:..:t> as {role} ({character}) · <#thread>"`), then `"ticked " + ", ".join(<t:..:t>)`.
      - The value is cut at 1024 characters on a comma boundary, ending in "…".
  - `myschedule(ctx, interaction, run_id=None)`:
    - sends up to 10 embeds;
    - with more events, adds content `"+N more: name, name"`;
    - with no ticks and no parties anywhere: "You haven't signed up for anything yet.".

- [ ] **Step 1: Write the failing tests**
  - `test_schedule_is_one_card_per_event_grouped_by_day`.
  - `test_party_line_comes_first_with_thread_link`.
  - `test_cancelled_and_closed_days_show_their_state`.
  - `test_availability_event_has_no_you_line`.
  - `test_more_than_ten_events_are_listed_by_name`.
  - `test_long_tick_list_is_cut_cleanly`.
  - `test_schedule_button_shows_only_that_event`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.** Remove `schedule_lines` once nothing else uses it (grep first).
- [ ] **Step 4: Run the new file, plus every test file that referenced `schedule_lines` or `/myschedule` (`grep -rl "myschedule\|schedule_lines" tests`).** Expected: PASS.
- [ ] **Step 5: Docs:** update the `/myschedule` mentions in `running-events.md`.
- [ ] **Step 6: Commit** "/myschedule: one card per event, grouped by day".

### Task 8: Timezone asked once, and a Timezone button in signups

**Files:**
- Modify: `bot/handlers.py` (`availability`), `bot/panel.py` (`TimezoneView`, `save_timezone`), `bot/views.py` (`AvailabilityView` row 4 button)
- Test: `tests/test_timezones.py`

**Interfaces:**
- Consumes: `mark_tz_asked`, `get_player`, `set_player_tz`, `ticked_keys`, `day_accepts_signups`.
- Produces:
  - `needs_tz_question(ctx, uid) -> bool`: the player has no `tz` and no `tz_asked_utc`.
  - `TimezoneView(ctx, user_id, guild_id, then=None)`:
    - with `then`, the first option list adds "Keep {server tz}" (value `-`) and the text reads "Before you sign up: which of these matches your clock right now?";
    - any choice calls `mark_tz_asked`, then `await then(interaction)`, which opens the `AvailabilityView` by editing the message.
  - `save_timezone(ctx, interaction, tz, owner=None)`: always marks asked.
    - With `owner` (an `AvailabilityView`) and ticks on days that still take signups, it replies by editing the picker into: "🕒 Saved: times show in {tz} now. Your ticked slots are now shown as: {list}. Still the times you meant? If not, fix them below." followed by a fresh `AvailabilityView` for the same run.
    - Ticks are never changed.
  - `AvailabilityView` gets `TimezoneButton` ("🕒 Timezone", row 4), which opens `TimezoneView(..., owner=self)`.
  - The old follow-up hint ("Not yours? Run /availability again…") is removed.

- [ ] **Step 1: Write the failing tests**
  - `test_first_signup_asks_the_timezone_first`.
  - `test_keeping_the_default_counts_as_asked`.
  - `test_players_with_a_timezone_are_not_asked`.
  - `test_changing_timezone_lists_open_ticks_and_keeps_them`.
  - `test_ticks_on_closed_days_are_not_listed`.
  - `test_signup_view_has_a_timezone_button`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `tests/test_timezones.py`, `tests/test_panel.py` and the availability view tests (`grep -rl AvailabilityView tests`).** Expected: PASS.
- [ ] **Step 5: Docs:** row 4 of `running-events.md` (the timezone line).
- [ ] **Step 6: Commit** "Timezone: asked once at the first signup, and a Timezone button in signups".

### Task 9: Whole suite

- [ ] **Step 1:** `uv run pytest -q -rs`. Expected: all pass, no new skips.
- [ ] **Step 2:** `grep -rn "live_runs\|ConfirmDeleteView\|announcement(" bot` shows no leftovers outside `db.py`'s definition (remove `live_runs` if unused).
- [ ] **Step 3: Commit** any leftovers: "Event lifecycle: tidy".
