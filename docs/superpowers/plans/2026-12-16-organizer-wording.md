# Organizer wording and create-form checklist Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/run create` reads as a numbered checklist with plain wording, and every organizer screen drops bot jargon and ambiguous date examples.

**Architecture:** `events.py` gets plain per-day lines and field-named errors; `event_form.py` builds the checklist on top of them; `run_edit.py`, `hub.py`, `handlers.py`, `commands.py`, `openings.py` get a wording pass, kept honest by one source-scanning test.

**Tech Stack:** Python 3.11+, discord.py 2.7 (`discord.ui` views, modals, `discord.ui.Label`), pytest with PostgreSQL.

**Spec:** `docs/superpowers/specs/2026-12-16-organizer-wording-design.md`

## Global Constraints

- Glossary (organizer text): cutoff → "closing time" / "signups close"; "X candidate slots" → "X party times"; event status draft → "not open yet"; snapshot → "the signups saved when the day closed"; the solver's `/draft` keeps its name.
- Typed-date examples: `as YYYY-MM-DD, like 2026-12-31`; date-time: `as YYYY-MM-DD HH:MM, like 2026-12-31 20:00`. No example date whose day is ≤ 12.
- Dates the bot shows stay written out (`%a %d %b`, "Thu 31 Dec").
- Errors from the event check: form field name first, spec key in parentheses: "Open signups at (announce.open_at) must look like 2026-12-31 20:00."
- Behaviour, the event spec format and player-facing text don't change. Tone: warm, direct, second person, short.
- Discord limits: message ≤ 2000 (render clips at 1990), button label ≤ 80, 5 items per row, modal title ≤ 45.
- Full suite: `uv run pytest -q -n 4`.

## Review Focus

1. A 14-day event with errors: checklist + day lines + problems must still fit 1990 characters → test in Task 2.
2. Switching the type between raid and availability and back keeps the right steps, numbers and highlight → test in Task 2.
3. JSON spec uploads (`/run create` with a file) still name the spec key in errors → test in Task 1.
4. The day menus appear after step 1 and stay after later steps (sync rebuilds `children`) → test in Task 2.
5. A step filled with its default value counts as set (✅), never as an error → test in Task 2.

---

### Task 1: Plain summary lines and field-named errors (`bot/events.py`)

**Files:**
- Modify: `bot/events.py`
- Test: `tests/test_events.py`

**Interfaces:**
- Produces: `FIELD_NAMES: dict[str, str]` (spec key → form label); `field(key: str) -> str` returning `"First party starts at (first_start)"`; `day_lines(plan) -> list[str]`, one line per day: `"Mon 02 Nov: 4 party times, 17:00–20:00, 90 min each · signups close Sun 01 Nov 20:00"` (no "signups close" part for availability plans); `describe(plan) -> str` unchanged signature, built from `day_lines`.
- FIELD_NAMES keys: `first_start` "First party starts at", `last_start` "Last party starts at", `slot_minutes` "Party length in minutes", `cutoff_at` "Signups close at", `cutoff.time` "Closing time", `cutoff.days_before` "How many days before", `cutoff_timezone` "Timezone", `announce.open_at` "Open signups at", `announce.message` "Message on the post", `party_size` "Group size".

- [ ] **Step 1: Write the failing tests**

```python
def test_the_summary_says_party_times_not_candidate_slots(ctx):
    plan, errors = events.resolve({"version": 1, "name": "X", "content": FIGHT, "days": ["2026-11-02"]},
                                  ctx.cfg, ctx.grid, ctx.db, ctx.now())
    text = events.describe(plan)
    assert not errors and "candidate" not in text and "party times" in text
    assert events.day_lines(plan)[0].startswith("Mon 02 Nov: ") and "signups close Sun 01 Nov 23:59" in events.day_lines(plan)[0]
    assert "Cutoff" not in text

def test_event_check_errors_name_the_form_field_then_the_key(ctx):
    spec = {"version": 1, "name": "X", "content": FIGHT, "days": ["2026-11-02"], "first_start": "25:00",
            "announce": {"open_at": "soon"}}
    _, errors = events.resolve(spec, ctx.cfg, ctx.grid, ctx.db, ctx.now())
    assert any(e.startswith("First party starts at (first_start) must look like") for e in errors)
    assert any("Open signups at (announce.open_at) must look like 2026-12-31 20:00" in e for e in errors)

def test_a_closing_time_after_the_first_party_is_explained_plainly(ctx):
    spec = {"version": 1, "name": "X", "content": FIGHT, "days": ["2026-11-02"], "cutoff": {"time": "23:00", "days_before": 0},
            "first_start": "17:00"}
    _, errors = events.resolve(spec, ctx.cfg, ctx.grid, ctx.db, ctx.now())
    assert any("closing time for Mon 02 Nov must be before its first party (17:00)" in e for e in errors)
```

Plus a JSON-upload test (Review Focus 3): `handlers.submit_event` with the bad `first_start` spec replies with text containing `(first_start)`.

- [ ] **Step 2: Run to see them fail** — `uv run pytest tests/test_events.py -q -n0 -k "party_times or form_field or closing_time"`. Expected: FAIL (`day_lines` missing, old wording).
- [ ] **Step 3: Implement** `FIELD_NAMES`, `field`, `day_lines`; route every `err(...)` that names a spec key through `field()`; reword cutoff errors with "closing time"; every example date → `2026-12-31` / `2026-12-31 20:00`; `describe` = header (`**name** · fight · N days, M party times`) + `day_lines` + `"Closing times are in {tz}."` (omitted for availability) + the announce/opening lines, "Stays a draft until…" → "Stays hidden from players until an organizer opens it with /run edit."
- [ ] **Step 4: Run** the three tests, then `uv run pytest tests/test_events.py tests/test_availability_events.py -q -n 4`; update assertions on old wording (`first_start must look like`, `candidate slots`). Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Event summary and checks in plain words: party times, closing time, form field names"`.

### Task 2: The checklist form (`bot/event_form.py`)

**Files:**
- Modify: `bot/event_form.py`
- Test: `tests/test_events.py`

**Interfaces:**
- Consumes: `events.day_lines(plan)`, `events.describe` (no longer used by the form).
- Produces: `EventFormView.steps() -> list[Step]` where `Step = (key, label, done, summary)`; keys `basics`, `times`, `close` (raid events only), `open`. Button labels `"1 Basics"`, `"2 Times"`, `"3 Signups close"`, `"4 When & where it opens"` (availability: `"3 When & where it opens"`).
- Done rules: basics = `draft.ready()`; times = any of first_start/last_start/slot_minutes set or a day override; close = any of cutoff_time/days_before/cutoff_timezone set; open = any of channel_id/role_id/message/open_at set.

- [ ] **Step 1: Write the failing tests** (in `tests/test_events.py`; existing tests switch to the new labels via a helper `button(view, label)`)

```python
def test_the_form_starts_as_a_checklist_with_only_basics_highlighted(ctx):
    view, text = open_form(ctx)
    assert "1 ⬜ Basics" in text and "Nothing is saved until you press **Create event**" in text
    labels = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert labels[:4] == ["1 Basics", "2 Times", "3 Signups close", "4 When & where it opens"]
    assert button(view, "1 Basics").style == discord.ButtonStyle.primary
    assert button(view, "2 Times").style == discord.ButtonStyle.secondary
    assert view.days_select not in view.children and view.day_edit not in view.children

def test_the_checklist_ticks_each_step_and_moves_the_highlight(ctx):
    # after Basics: "1 ✅ Basics: UWU week 1 · <fight> · Mon 02 Nov – Thu 05 Nov (4 days)", day menus shown,
    # "2 Times" primary; after Times: "2 ✅ Times", "3 Signups close" primary, day menus still shown

def test_step_4_says_the_event_stays_hidden_until_it_is_set(ctx, channels):
    # before: "stays hidden from players until you open it with /run edit"; after open_at: "4 ✅ When & where it opens"

def test_an_availability_event_has_three_steps_and_switching_back_restores_four(ctx):
    # labels ["1 Basics", "2 Times", "3 When & where it opens"]; back to raid: four labels again, highlight correct

def test_a_step_filled_with_its_default_counts_as_set(ctx):
    # Times filled with the config's own day_start/last_start/slot_minutes → "2 ✅ Times", no errors

def test_form_examples_use_dates_that_cant_be_misread(ctx):
    # every TextInput placeholder/default example and Label description in BasicsModal, TimesModal, CutoffModal,
    # DayModal, AnnounceModal: each \d{4}-\d\d-(\d\d) has day > 12; date fields' descriptions contain "YYYY-MM-DD"

def test_a_long_event_with_problems_still_fits_one_message(ctx):
    # 14 days, bad first_start → len(view.render()) <= 1990 and "Fix these" in it
```

- [ ] **Step 2: Run to see them fail** — `uv run pytest tests/test_events.py -q -n0 -k "checklist or step_4 or three_steps or default_counts or misread or long_event"`. Expected: FAIL.
- [ ] **Step 3: Implement** `steps()`; `render()` = head, intro (two short lines), checklist lines (`f"{n} {'✅' if done else '⬜'} {label}: {summary}"`, ⬜ summaries end with "(default)" or the step-4 hidden note), problems block or `day_lines`, notice; `sync()` adds the day menus only when basics is done, numbers the buttons from the step list, makes the first not-done step primary (all secondary when all done), Create stays disabled until a plan resolves. Rename `AnnounceModal` title to "When and where signups open" and its labels to "Channel for the sign-up post", "Role to ping", "Message on the post", "Open signups at"; Times fields "First party starts at", "Last party starts at", "Party length in minutes"; Cutoff modal titled "When signups close", fields "Closing time", "How many days before", "Timezone"; Basics dates description "As YYYY-MM-DD, like 2026-12-31 to 2027-01-03"; `day_edit` placeholder "Change one day (its times or closing time)".
- [ ] **Step 4: Run** the new tests, then `uv run pytest tests/test_events.py tests/test_availability_events.py tests/test_timezones.py -q -n 4`. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "/run create: a numbered checklist, the next step highlighted, 'When & where it opens' instead of Announce"`.

### Task 3: `/run edit` wording (`bot/run_edit.py`)

**Files:**
- Modify: `bot/run_edit.py`
- Test: `tests/test_run_edit.py`

**Interfaces:** none new; labels change: "Change cutoff" → "Change closing time"; modal title `f"Closing time of {day_label(day)}"`; day states "open, closes …", "not open yet, would close …", "closed …", "exported (closed …)"; header shows `not open yet` for status draft.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_edit_panel_speaks_of_closing_times(ctx, make_run):
    # panel(ctx): a button labelled "Change closing time"; the header of a draft run says "not open yet" and not "· draft ·"
def test_edit_examples_use_dates_that_cant_be_misread(ctx, make_run):
    # CutoffModal / DaysModal placeholders: every date has day > 12; a bad typed closing time replies with "as YYYY-MM-DD HH:MM, like 2026-12-31 20:00"
```

- [ ] **Step 2: Run to see them fail** — `uv run pytest tests/test_run_edit.py -q -n0 -k "closing_times or misread"`. Expected: FAIL.
- [ ] **Step 3: Implement** the glossary over every string a user sees in `run_edit.py` (buttons, modal titles, placeholders, replies, notices); docstrings and log lines stay.
- [ ] **Step 4: Run** `uv run pytest tests/test_run_edit.py tests/test_event_lifecycle.py tests/test_days.py -q -n 4`, updating assertions on old wording. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "/run edit in plain words: closing time, not open yet, unambiguous date examples"`.

### Task 4: Hub, status, /draft replies, command descriptions, and a guard test

**Files:**
- Modify: `bot/hub.py`, `bot/handlers.py`, `bot/commands.py`, `bot/openings.py`
- Create: `tests/test_wording.py`

**Interfaces:** none new.

- [ ] **Step 1: Write the failing guard test** `tests/test_wording.py`: parse each of `bot/event_form.py, events.py, run_edit.py, hub.py, handlers.py, commands.py, openings.py` with `ast`; collect string constants (including f-string parts), skipping docstrings, arguments of calls to `.debug/.info/.warning/.error/.exception`, bare identifiers (`^[\w.]+$`, e.g. the key `"cutoff"`), and spec keys in parentheses (`\([\w.]+\)` is removed before matching, so `(cutoff.time)` in an error is fine); assert none matches `\b(cutoffs?|candidate|snapshots?)\b` (case-insensitive) and every `\b\d{4}-\d\d-(\d\d)\b` has day > 12. An `ALLOWED` set holds exact strings that must keep a word (none expected).

```python
def test_organizer_text_has_no_jargon_or_ambiguous_dates():
    problems = [f"{path}:{line}: {text!r}" for path, line, text in organizer_strings() if bad(text)]
    assert problems == []
```

- [ ] **Step 2: Run** `uv run pytest tests/test_wording.py -q -n0`. Expected: FAIL listing the remaining strings (hub, handlers, commands, openings, plus anything Tasks 1–3 missed).
- [ ] **Step 3: Fix each listed string** with the glossary: `DAY_HINT = "Days look like YYYY-MM-DD, for example 2026-12-31."`; command parameter descriptions `"The day as YYYY-MM-DD, like 2026-12-31 (default: …)"`; `/run edit` description "Open or close an event or a day, change closing times, rename it"; hub next step "Signups are open. Check the slots that are short, then wait for signups to close."; openings "Every day of this run has already closed, so nobody could sign up. Change a day's closing time in /run edit first."
- [ ] **Step 4: Run** `uv run pytest -q -n 4` and update assertions on old wording. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -m "Organizer replies, hub and command help in plain words; a test keeps jargon and ambiguous dates out"`.

### Task 5: Docs

**Files:**
- Modify: `docs/running-events.md` (row 1: the form as a checklist, button names; row 3: Change closing time), `README.md` if it names the form's buttons, `docs/event-spec.md` only where it quotes error text.

- [ ] **Step 1:** Update the text to the new names and order.
- [ ] **Step 2:** `grep -n "Announce\*\*\|Change cutoff\|candidate slots" docs/running-events.md README.md` — Expected: no output.
- [ ] **Step 3: Commit** `git commit -m "Docs: the create form's checklist and the new organizer wording"`.
