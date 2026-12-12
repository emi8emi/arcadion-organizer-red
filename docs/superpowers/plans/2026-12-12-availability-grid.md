# Availability events: bare-bones signups and a grid card — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Availability events lose the raid machinery (cutoffs, snapshots, per-day close/reopen) and organizers get a grid card, privately and optionally as a live message in a channel.

**Architecture:** Availability stays a run mode. Its day "cutoff" becomes the day's last slot start, set by `events.resolve`, so every existing "is this day open" check works unchanged; snapshots skip the mode. A new `bot/grid_card.py` builds the embed; `/run status` shows it; the `/run edit` panel posts a live copy that the minute loop keeps current, like the announcement card.

**Tech Stack:** Python 3.11+, discord.py 2.7, PostgreSQL via `bot/pg.py`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-12-availability-grid-design.md`

## Global Constraints

- Raid ("roles") events behave exactly as before.
- Schema changes only through a new migration `dashboard/server/app/migrations/0034_availability_grid.sql`; bump `REQUIRED_SCHEMA_VERSION` in `bot/db.py` to 34 in the same task. All SQL lives in `bot/db.py`.
- No image and no new dependency: the grid is a `discord.Embed`.
- Colors relative to `party_size`: 🟩 n ≥ size, 🟨 2n ≥ size, 🟥 n > 0, ⬛ n = 0.
- Days stay New York days; times are shown in a timezone (organizer's own for the private card, the server's `/settings` timezone else New York for the live card — `services.user_tz(ctx, None, guild_id)`).
- Missing channels never crash; another server's channel is refused; a missing permission on edit goes through `retries`.
- Player-facing text in the bot's existing tone (short, plain, no jargon).
- Full suite: `uv run pytest -q -rs -n 4`.

## Review Focus

1. A 14-day event with 25 slots a day overflows Discord's 6000-character embed limit → the card shows the first days that fit and a "+N more days" line instead of failing (test in Task 3).
2. A player re-saves a day after some of its slots started → ticks on started slots are kept, not wiped (test in Task 2).
3. An availability event created before this change (stored spec with a `cutoff`, cutoffs before the first slot) → adding days still works and its days are open until their last slot (tests in Task 1).
4. The live grid's message was deleted by hand, or the bot lost permission → updates stop quietly / are retried, and the minute loop keeps running (tests in Task 4).
5. `party_size` 1 → every slot with anyone is 🟩 (test in Task 3).

---

### Task 1: No cutoffs or snapshots for availability events

**Files:**
- Create: `dashboard/server/app/migrations/0034_availability_grid.sql`
- Modify: `bot/events.py` (`resolve`), `bot/db.py` (`REQUIRED_SCHEMA_VERSION`, `snapshot_candidates`), `bot/run_edit.py` (`close_event`), `bot/snapshots.py` (`ensure_snapshot`)
- Test: `tests/test_availability_events.py`

**Interfaces:**
- Produces: for availability plans, `plan.cutoffs[day] == plan.days[i].slots[-1].start_utc`; columns `runs.grid_channel_id TEXT`, `runs.grid_message_id TEXT`, `runs.grid_hash TEXT` (used by Task 4).

Migration 0034: add the three `runs` columns; then for runs with `mode = 'availability'`, set each day's `cutoff_utc` and `planned_cutoff_utc` to the max `start_utc` of its slots (`substr(slot_key, 1, 10) = day`).

- [ ] **Step 1: Write the failing tests**

```python
def test_an_availability_day_is_open_until_its_last_slot(ctx):
    plan, errors = resolve(ctx, spec(first_start="17:00", last_start="20:00", slot_minutes=90))
    assert errors == [] and plan.cutoffs["2026-11-02"] == plan.days[0].slots[-1].start_utc

def test_availability_events_refuse_a_cutoff(ctx):
    _, errors = resolve(ctx, spec(cutoff={"time": "20:00", "days_before": 1}))
    assert any("no cutoff" in e for e in errors)
    _, errors = resolve(ctx, spec(days=[{"date": "2026-11-02", "cutoff_at": "2026-11-01 18:00"}]))
    assert any("no cutoff" in e for e in errors)

def test_a_stored_availability_spec_with_a_cutoff_still_resolves(ctx):
    plan, errors = events.resolve(spec(cutoff={"time": "20:00", "days_before": 1}), ctx.cfg, ctx.grid, ctx.db,
                                  NOW, stored=True)
    assert errors == [] and plan.cutoffs["2026-11-02"] == plan.days[0].slots[-1].start_utc

def test_no_snapshot_is_taken_for_an_availability_day(ctx, clock):
    run = make(ctx)
    clock["now"] = datetime(2026, 11, 4, tzinfo=UTC)          # every slot is over
    assert take_due_snapshots(ctx.db, clock["now"], ctx.cfg) == []
    run_edit.close_event(ctx, ctx.db.run(run["id"]))
    assert all(r["snapshot_utc"] is None for r in ctx.db.run_days(run["id"]))

def test_a_player_can_still_tick_after_the_old_evening_before_cutoff(ctx, clock):
    run = make(ctx)
    clock["now"] = datetime(2026, 11, 2, 12, tzinfo=UTC)     # past 23:59 the evening before, before the slots
    assert [d["day"] for d in open_days(ctx, ctx.db.run(run["id"]))] == ["2026-11-02", "2026-11-03"]
```

(`take_due_snapshots` from `bot.snapshots`, `open_days` from `bot.services`, `run_edit` from `bot`; `clock` is the existing fixture — set `ctx.now` from it the way other tests in this file do.)

- [ ] **Step 2: Run, expect FAIL** — `uv run pytest tests/test_availability_events.py -q -n0` (cutoff equals the evening-before default; snapshots taken).

- [ ] **Step 3: Implement**
  - `resolve`: when `mode == "availability"`, any `cutoff` key or a day's `cutoff_at` is an error ("Availability events have no cutoff: each slot stays open until it starts.") unless `stored`, where they are ignored; `closes = slots[-1].start_utc`, and the "cutoff must be before the first slot" check is skipped.
  - Migration 0034 as described; `REQUIRED_SCHEMA_VERSION = 34`.
  - `snapshot_candidates`: only `r.mode = 'roles'`. `close_event`: for availability, set the cutoff of days still open to now but take no snapshot. `ensure_snapshot`: no-op for availability runs.

- [ ] **Step 4: Run, expect PASS** — same command, then `uv run pytest tests/test_events.py tests/test_snapshots.py tests/test_run_edit.py tests/test_event_lifecycle.py -q -n 4`.

- [ ] **Step 5: Commit** — "Availability events: no cutoffs or snapshots, each day open until its last slot".

### Task 2: Trim the signup menu, the form and the panel

**Files:**
- Modify: `bot/views.py` (`AvailabilityView.sync`, `SlotSelect.callback`), `bot/event_form.py` (Cutoff button, day modal `cutoff_at`), `bot/run_edit.py` (panel items)
- Test: `tests/test_availability_events.py`, `tests/test_run_edit.py`

**Interfaces:**
- Consumes: Task 1 (availability days open until the last slot).
- Produces: `RunEditView` has `live_grid_button` slot in row 3 reserved for Task 4 (Task 4 adds it).

- [ ] **Step 1: Write the failing tests**

```python
def test_started_slots_leave_the_menu_but_keep_their_ticks(ctx, clock):
    run = make(ctx, first_start="17:00", last_start="20:00", slot_minutes=90)
    ctx.db.set_day_availability(run["id"], 5, "2026-11-02", ["2026-11-02T17:00", "2026-11-02T20:00"])
    clock["now"] = datetime(2026, 11, 2, 23, tzinfo=UTC)     # 18:00 ET: 17:00 has started
    view = AvailabilityView(ctx, ctx.db.run(run["id"]), "5", "P5"); view.day = "2026-11-02"; view.sync()
    assert "2026-11-02T17:00" not in [o.value for o in view.slot_select.options]
    view.slot_select._values = ["2026-11-02T18:30"]
    run_async(view.slot_select.callback(player(5)))
    assert sorted(ctx.db.ticked_keys(run["id"], "5")) == ["2026-11-02T17:00", "2026-11-02T18:30"]

def test_the_form_has_no_cutoff_step_for_availability(ctx):
    view = event_form.EventFormView(ctx, 1, 100)        # use the form's real constructor
    view.draft.mode = "availability"; view.sync()
    assert "Cutoff" not in [getattr(c, "label", None) for c in view.children]

def test_the_panel_of_an_availability_event_has_no_day_buttons(ctx):
    run = make(ctx)
    labels = [getattr(c, "label", None) for c in run_edit.RunEditView(ctx, ctx.db.run(run["id"]), 1).children]
    assert not {"Close this day now", "Reopen this day", "Change cutoff"} & set(labels)
```

(Match the real class names and constructors in `event_form.py` / `run_edit.py`; the assertions are what matters.)

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** — for availability runs: the slot menu lists only slots with `start > now` (still at most 25); `SlotSelect.callback` keeps ticks on started slots the way it keeps ticks past 25; the form hides the Cutoff button and the day modal's `cutoff_at` field; the panel does not add `close_day_button`, `reopen_day_button`, `cutoff_button`.
- [ ] **Step 4: Run, expect PASS** — `uv run pytest tests/test_availability_events.py tests/test_run_edit.py tests/test_events.py tests/test_event_form*.py -q -n 4`.
- [ ] **Step 5: Commit** — "Availability events: menu, form and panel without cutoffs".

### Task 3: The grid card, and `/run status` shows it

**Files:**
- Create: `bot/grid_card.py`
- Modify: `bot/handlers.py` (`run_status`)
- Test: `tests/test_grid_card.py`

**Interfaces:**
- Produces:
  - `grid_card.render(ctx, run, tz_name) -> discord.Embed`
  - `grid_card.card_hash(embed) -> str` (SHA-256 of `embed.to_dict()` without `timestamp`)
  - `grid_card.who_text(ctx, run, day, tz_name) -> str` — each slot of `day` with the names of who ticked it
  - `grid_card.GridView(ctx, run, user_id)` — private view with a day `Select`; picking a day edits the message to the card plus `who_text`.

Card: title `"{name}: availability"` plus `" (finished)"` / `" (cancelled)"` by `event_phase`; description: `"{people} people · groups of {size}"`, `"Times in {tz} · 🟩 a full group  🟨 half or more  🟥 fewer  ⬛ nobody"`, `"Best: …"` (up to 3 slots with the most people, ties by time, only n > 0; omitted when nobody ticked). One inline field per New York day, name `day_label(day)`, each line `` `HH:MM` 🟩 n `` (⬛ lines have no number; a slot falling on another weekday in `tz` gets `"Tue "` before the time; a started slot's time is struck through `~~`HH:MM`~~`). If the embed would exceed 5800 characters, drop days from the end and add a field `"+N more days"` with value `"Use /run status day: to see them."`.

- [ ] **Step 1: Write the failing tests**

```python
def test_cells_are_colored_by_group_size_and_the_best_slots_are_named(ctx): ...
    # size 4; ticks: 17:00 → 4 people, 18:30 → 2, 20:00 → 1, another slot 0
    # field "Mon 2" lines: "`17:00` 🟩 4", "`18:30` 🟨 2", "`20:00` 🟥 1", and a "⬛" line; description has "Best: Mon 2 17:00 (4)"
def test_group_size_one_makes_every_ticked_slot_green(ctx): ...
def test_times_follow_the_timezone_and_name_another_weekday(ctx): ...   # Asia/Tokyo: "Tue " prefix
def test_started_slots_are_struck_through_but_counted(ctx, clock): ...
def test_a_card_too_long_for_discord_lists_how_many_days_are_left_out(ctx): ...
    # 14 days × 25 slots: len(embed) <= 6000 and a field named "+N more days"
def test_run_status_of_an_availability_event_is_the_card_in_the_organizers_timezone(ctx): ...
    # FakeInteraction response carries an embed whose description says the organizer's tz; a GridView is attached
def test_picking_a_day_lists_who_is_free(ctx): ...
```

- [ ] **Step 2: Run, expect FAIL** (`ModuleNotFoundError: bot.grid_card`).
- [ ] **Step 3: Implement** `bot/grid_card.py` and route `run_status` for availability runs to `say(interaction, embed=..., view=GridView(...))` (keep the "Recent changes" follow-up). Count people per slot from `db.tick_rows(run_id, snapshots=False)`.
- [ ] **Step 4: Run, expect PASS** — `uv run pytest tests/test_grid_card.py tests/test_availability_events.py -q -n 4`.
- [ ] **Step 5: Commit** — "Availability events: a grid card for organizers in /run status".

### Task 4: Live grid in a channel

**Files:**
- Modify: `bot/grid_card.py`, `bot/db.py`, `bot/run_edit.py` (panel button), `bot/app.py` (minute loop step), `docs/event-spec.md`, `docs/running-events.md`
- Test: `tests/test_grid_card.py`

**Interfaces:**
- Consumes: Task 1 columns; Task 3 `render`, `card_hash`.
- Produces:
  - `DB.set_live_grid(run_id, channel_id, message_id)` (None, None clears and resets `grid_hash`), `DB.set_grid_hash(run_id, h)`, `DB.live_grid_runs()` (runs with a `grid_message_id`)
  - `grid_card.post_live(ctx, run, channel_id) -> str` (the reply text: posted, or why not)
  - `grid_card.stop_live(ctx, run) -> str`
  - `grid_card.refresh_live_grids(ctx) -> int` (edits made; minute loop, isolated step)
  - retries runner kind `"grid_edit"` (payload `{"run_id"}`)

- [ ] **Step 1: Write the failing tests** (reuse `Chan`/`Msg` fakes like `tests/test_announce_card.py`):

```python
def test_posting_a_live_grid_stores_it_and_a_tick_updates_it_within_a_minute(ctx, chan): ...
def test_an_unchanged_grid_is_not_edited(ctx, chan): ...
def test_stop_deletes_the_message_and_clears_it(ctx, chan): ...
def test_a_channel_of_another_server_is_refused(ctx, chan): ...
def test_a_finished_event_gets_a_last_update_and_then_stops(ctx, chan, clock): ...
def test_a_deleted_grid_message_stops_the_updates_quietly(ctx, chan): ...
def test_a_refused_edit_is_retried(ctx, chan): ...
def test_the_panel_offers_live_grid_and_then_stop_live_grid(ctx, chan): ...
```

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** — panel button **Live grid** (row 3, availability only) opens a private view with a `ChannelSelect` (text channels) and a **Post** button calling `post_live`; when a grid is posted the button reads **Stop live grid** and calls `stop_live`. `post_live` checks the channel's guild equals the run's, posts `render(ctx, run, user_tz(ctx, None, run["guild_id"]))`, stores ids and hash; a `Forbidden` on post replies "I can't post in <#id>: I'm missing a permission there." `refresh_live_grids`: for each live run, render; edit only when the hash differs; `NotFound` → clear; `Forbidden` → `retries.add_if_forbidden(..., "grid_edit", ...)`; after a successful edit while the phase is finished, or cancelled and no longer undoable, clear the ids. Add the step to the minute loop in `bot/app.py` in its own try/except like the other steps. Update both docs files.
- [ ] **Step 4: Run, expect PASS** — `uv run pytest tests/test_grid_card.py tests/test_loop_isolation.py -q -n 4`, then the full suite.
- [ ] **Step 5: Commit** — "Availability events: a live grid card in a chosen channel".
