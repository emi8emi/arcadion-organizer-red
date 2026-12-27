# /availability empty slots and Limits Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** an empty signup is obvious inside the /availability menu, and Limits looks like Roles.

**Architecture:** all in `bot/views.py` (`AvailabilityView.render` / `sync`, `LimitsButton`); copy in constants.

**Tech Stack:** discord.py, pytest.

**Spec:** `docs/superpowers/specs/2026-12-20-availability-clarity-design.md`

## Global Constraints
- No slots ticked stays "not signed up"; Done's wording is unchanged.
- Copy, verbatim: `NO_SLOTS_WARNING = "⚠ **No time slots ticked yet.** Open the slots list below and tick every time you can make. With none ticked, you won't be placed in any party."`;
  placeholder `Tick every slot you can make on {day_label}`; day line suffix ` · {n} ticked`;
  Limits `⚙ Limits: {max_per_day}/day` (green) / `⚙ Limits (pick prog first)` (grey, disabled).

## Review Focus
- Availability-only events (`run.mode == "availability"`): warning and placeholder apply; no Limits button.
- A locked (closed) day keeps `<day> (locked)` as its placeholder.
- Ticks on other days only: no top warning, but the edited day reads `· 0 ticked` and asks in the placeholder.
- Prog picked while the menu is open: the Limits button turns green on that redraw.
- Message length: both warnings plus the tick list still fit (render clips at 1990).

---

### Task 1: Slots stand out when empty

**Files:** Modify `bot/views.py`; Test `tests/test_handlers.py`.

- [ ] **Step 1: Failing test** `test_an_empty_signup_says_so_in_the_menu`: fresh menu → content starts with
  NO_SLOTS_WARNING (before the roles warning), `view.slot_select.placeholder == "Tick every slot you can make on Sun 01 Nov"`,
  `"· 0 ticked"` in content; tick one slot on another day → warning gone, still `· 0 ticked` for the edited day.
  Same warning in an availability-only event.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** add `NO_SLOTS_WARNING`; in `render` prepend it when `keys` is empty, append ` · N ticked` (edited
  day) to the Editing line; in `sync` the open-day placeholder becomes the new copy.
- [ ] **Step 4:** run it plus `tests/test_handlers.py tests/test_days.py tests/test_availability_events.py`; fix
  assertions on the old placeholder/Editing text only where the copy changed.
- [ ] **Step 5:** commit.

### Task 2: Limits looks like Roles

**Files:** Modify `bot/views.py`, `docs/running-events.md`; Test `tests/test_handlers.py`.

- [ ] **Step 1: Failing test** `test_limits_button_shows_what_is_set`: no prog → grey, disabled,
  `"⚙ Limits (pick prog first)"`; pick prog through `prog_select.callback` → green, `"⚙ Limits: 2/day"`;
  save max_per_day 3 → `"⚙ Limits: 3/day"` after redraw. Update `test_menu_limits_modal_saves_and_validates`:
  the early click is a disabled button (the guard text stays for stale menus, call the callback directly).
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** set label/style/disabled in `sync` (not simple mode) from `get_player` + `get_limits`.
- [ ] **Step 4:** full suite `uv run pytest -q -n 4` green; docs line in `docs/running-events.md`.
- [ ] **Step 5:** commit.
