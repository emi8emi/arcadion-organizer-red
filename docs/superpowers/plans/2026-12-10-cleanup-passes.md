# Cleanup Passes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Count how often each character got past each `cleanup` prog point, and seat low/medium-trust players as still
progging the first cleanup they have not proven.

**Architecture:** A new `bot/cleanup_passes.py` decides which cleanups need counting and counts passes from pulls the
scan already has (summary first, the full scorer only for pulls in the cleanup's own phase). Passes are stored per pull in a
new table. `trust.place` reads the counts through `Evidence.passes`. The old "consistent" prog mode is removed.

**Tech Stack:** Python 3.11+, PostgreSQL (`bot/db.py`, `?` placeholders), pytest (`uv run pytest`).

**Spec:** `docs/superpowers/specs/2026-12-10-cleanup-passes-design.md`

Branch `cleanup-passes` in `.claude/worktrees/cleanup-passes`, stacked on `trust-seating-v2` (PR #37).

## Global Constraints

- Tag name `cleanup` (`trust.ROADBLOCK`). Config defaults: `cleanup_passes_needed` 3, `cleanup_proven_distance` 3,
  `cleanup_score_cap` 10, in `bot/config.py` DEFAULTS and `config.json`.
- A pull **passes** cleanup `c` when its checkpoint is `> c` (a kill of the fight or of an earlier part included).
- **Proven:** a cleanup is proven when the character has cleared the fight (`kills > 0`), OR the FFLogs logs (before
  rust) are `>= c + cleanup_proven_distance`, OR it has `>= cleanup_passes_needed` passes.
- High trust ignores cleanups (no cap, no steps), and its passes are still counted.
- `passes` unknown (None) means the seating is exactly the same as trust v2.
- Schema: migration `0027_cleanup_passes.sql`, `REQUIRED_SCHEMA_VERSION = 27`. Never edit an applied migration.
- What players see as their prog (prog_scores, character_progress.checkpoint_idx, `/prog`) is not changed by passes.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

- A report re-read by a later full scan must not add a second pass for the same pull (PK on the pull).
- A prog point file change (fingerprint differs) makes old counts unknown for trust until a full read recounts them.
- Split fights (M12S): a kill of an earlier part passes that part's cleanups; scoring uses `_part_doc`.
- Pulls the character was not in (shared reports) must never count. Use the same `_actor_ids` and `friendlyPlayers`
  check as `_best_pull`.
- The FFLogs cost of a scan with no unproven cleanups must not change. The scripted-logs query count is the same as
  before.

---

### Task 1: Storage

**Files:**
- Create: `dashboard/server/app/migrations/0027_cleanup_passes.sql`
- Modify: `bot/db.py` (`REQUIRED_SCHEMA_VERSION`, three methods near `fight_dates`)
- Test: `tests/test_prog_map_db.py`

**Interfaces — Produces:**
- `DB.pass_pulls(lodestone_id: str, fight_id: int) -> tuple[str | None, dict[int, set[tuple[str, int]]]]`: the
  stored `passes_hash` and the stored pass pulls per cleanup idx.
- `DB.save_cleanup_passes(lodestone_id, fight_id, passes: dict[int, Iterable[tuple[str, int]]], points_hash: str | None, full: bool) -> None`.
  When `full` and the stored hash differs from `points_hash`, delete the fight's rows first. Insert with
  `ON CONFLICT DO NOTHING`. When `full`, set `character_progress.passes_hash = points_hash`.
- `DB.cleanup_passes(lodestone_ids, fight_id, points_hash) -> dict[str, dict[int, int]]`: counts, only for lodestones
  whose `passes_hash == points_hash`. Missing lodestone = unknown.

- [ ] **Step 1: Write the failing tests** in `tests/test_prog_map_db.py`:
  - `test_passes_are_stored_once_per_pull`: save `{5: [("R1", 1), ("R1", 2)]}` with full=True, then
    `{5: [("R1", 2), ("R2", 3)]}` with full=False. `cleanup_passes(["L"], fid, "h1") == {"L": {5: 3}}`.
  - `test_passes_are_unknown_until_a_full_count`: only an incremental save gives `cleanup_passes(...) == {}`, and
    `pass_pulls` returns `(None, {5: {...}})`.
  - `test_a_full_count_with_new_points_starts_over`: full save under "h1" (2 pulls), then full save under "h2" with
    one other pull. The h2 count is 1 and the h1 count is `{}`.
  - Each test first creates the `character_progress` row with `upsert_progress`.
- [ ] **Step 2: Run** `uv run pytest tests/test_prog_map_db.py -q -n0 -k passes`. Expected: FAIL (no method).
- [ ] **Step 3: Migration.** Add the table
  `cleanup_passes (lodestone_id TEXT NOT NULL, fight_id INTEGER NOT NULL, checkpoint_idx INTEGER NOT NULL, report_code TEXT NOT NULL, fight_no INTEGER NOT NULL, PRIMARY KEY (lodestone_id, fight_id, checkpoint_idx, report_code, fight_no))`
  and `ALTER TABLE character_progress ADD COLUMN passes_hash TEXT;`. Add the three methods and bump the version to 27.
- [ ] **Step 4: Run** the same tests, plus `uv run pytest tests/test_migrations.py -q -n0` if that file exists.
  Expected: PASS.
- [ ] **Step 5: Commit** "Cleanup passes: storage".

### Task 2: Counting (`bot/cleanup_passes.py`)

**Files:**
- Create: `bot/cleanup_passes.py`
- Modify: `bot/config.py`, `config.json` (the three keys)
- Test: `tests/test_cleanup_passes.py` (reuses `ScriptedLogs`, `fpull`, `ann`, `use_files` and the `full` fixture from
  `test_prog_map.py`; import them, and make `full` autouse in the new file the same way)

**Interfaces — Produces:**
- `TAG = "cleanup"`.
- `proven(idx: int, shown: int | None, kills: int, count: int | None, cfg) -> bool`: the Global Constraints rule.
  `count` None is not proof.
- `to_count(doc, logs: int | None, kills: int, cfg) -> list[int]`: the idxs of cleanup points `c < logs` that are not
  proven by a clear or by distance, ascending.
- `async count(meter, ctx, char, target, cands, need: dict[int, int], known: set[tuple[str, int]], cache) -> dict[int, list[tuple[str, int]]]`.
  `cands` is the scan's `[(code, start, f)]` for this target. `need` is {cleanup idx: passes still missing}.
- `from_state(doc, state) -> dict[int, list[tuple[str, int]]]`: for party-end and hand-given scoring. A pull in
  `state["pulls"]` (key `"CODE#fid"`) passes `c` when `highest > c` or `kill`.

**`count` algorithm** (fixed here; the tests pin it):
```
in_pull(code, f) = await prog_map._actor_ids(meter, code, char, cache) & set(f["friendlyPlayers"] or [])
summ(f) = prog_map.summary_checkpoint(target, f) (None -> -1); a kill of a final encounter -> clear idx
for c in sorted(need):
    got = []
    for each cand not in known and not already in got, where summ(f) > c, newest first: if in_pull: got.append
        stop when len(got) == need[c]
    if short: same-phase cands (phase of summ(f) == phase of c, summ(f) <= c, not known), sorted by rank_key desc:
        while budget (cfg cleanup_score_cap, shared by every cleanup in this call) remains:
            skip pulls the character was not in;
            idx = scored.get(key) or await prog_map._full_checkpoint(...)   # cache per pull across cleanups
            if idx is None or idx <= c: break        # the furthest same-phase pull failed: the rest won't pass
            got.append; stop at need[c]
    out[c] = got
```

- [ ] **Step 1: Write the failing tests:**
  - `test_proven_by_clear_distance_or_count`: `proven(5, 8, 0, None, CFG)` is True (distance 3).
    `proven(5, 7, 0, None, CFG)` is False. `proven(5, 6, 1, None, CFG)` is True (clear). `proven(5, 6, 0, 3, CFG)` is
    True. `proven(5, 6, 0, 2, CFG)` is False.
  - `test_to_count_skips_cleanups_far_below_or_above_the_logs`: real DSR doc (cleanups 1, 2, 3, 4, 8, 9, 11).
    `to_count(dsr, 5, 0, CFG) == [3, 4]` and `to_count(dsr, 5, 1, CFG) == []`.
  - `test_a_pull_in_a_later_phase_passes_free`: TEA (Limit Cut Fresh, cleanup 2). Three pulls in later phases with Ann
    in them. `count(...)` with need {2: 3} returns 3 pulls and calls the full scorer 0 times (`full` fixture calls
    empty).
  - `test_a_pull_the_character_was_not_in_does_not_count`: players=(5,) gives `{2: []}`.
  - `test_same_phase_pulls_are_scored_furthest_first_and_stop_at_a_fail`: UWU Gaols (5, phase Titan). Four Titan-phase
    pulls ranked by boss %. The `full` fixture scores the best two at 6 and the third at 5. Need {5: 3} gives 2
    passes, and exactly 3 pulls were scored.
  - `test_scoring_stops_at_the_cap`: `cleanup_score_cap` 2 with four passing pulls gives 2 passes and 2 scored.
  - `test_known_pulls_are_not_counted_again`: `known` holds one of the passes, so it is not returned.
  - `test_from_state_counts_pulls_past_each_cleanup`: a state with pulls at highest 4, 6 and kill gives
    `{5: [the 6 one, the kill]}` (UWU doc).
- [ ] **Step 2: Run** `uv run pytest tests/test_cleanup_passes.py -q -n0`. Expected: FAIL (no module).
- [ ] **Step 3: Implement** the module and the config keys (with comments in `bot/config.py`'s style).
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** "Cleanup passes: counting".

### Task 3: Counting in the scan and at party end

**Files:**
- Modify: `bot/prog_map.py` (`scan_character`), `bot/prog_queue.py` (`_party_end`)
- Test: `tests/test_prog_map.py`, `tests/test_prog_queue.py`

**Interfaces — Consumes:** Task 1 DB methods; Task 2 `to_count`, `count`, `from_state`.

In `scan_character`, for each uncleared target after its best pull is known (also when there is no best pull: skip):
take `logs` as `row["checkpoint_idx"]` (merged with the stored progress's checkpoint, the higher one). Read
`(hash, stored) = db.pass_pulls(...)`. When the read is full and `hash != progpoints.fingerprint(t.doc)`, treat
`stored` as empty. Set `need = {c: N - len(stored.get(c, ()))}` for c in `to_count(...)` where that is > 0. Call
`count` with `known` = the union of `stored`, and keep the result. In the persist block, call
`save_cleanup_passes(lid, fight, found, fingerprint, full=not incremental)` for every target (cleared ones with `{}`, so
a full read marks them counted).

In `_party_end`, after `score_character`, call `save_cleanup_passes(..., cleanup_passes.from_state(doc, state), None, full=False)`.

- [ ] **Step 1: Write the failing tests:**
  - `test_prog_map.py::test_the_scan_stores_cleanup_passes`: TEA, best pull in phase abs 4, plus two more later-phase
    pulls. After `scan`, `ctx.db.cleanup_passes(["LANN"], fid, fingerprint) == {"LANN": {2: 3}}`.
  - `test_prog_map.py::test_a_rescan_does_not_double_count`: scan twice (full). The count is still 3.
  - `test_prog_map.py::test_no_cleanup_to_count_costs_nothing_extra`: a TEA best pull at abs 5 (logs ≥ 2 + 3) asks the
    same queries as before this change. Assert the exact `len(logs.queries)` measured on the parent commit.
  - `test_prog_queue.py::test_party_end_adds_passes_from_scored_pulls`: follow the file's existing party-end test
    setup. Scripted scoring reaches past a cleanup, so one pass row is stored.
- [ ] **Step 2: Run** `uv run pytest tests/test_prog_map.py tests/test_prog_queue.py -q -n0 -k "pass or costs_nothing"`.
  Expected: the new tests FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_prog_map.py tests/test_prog_queue.py tests/test_cleanup_passes.py -q`.
  Expected: PASS.
- [ ] **Step 5: Commit** "Cleanup passes: count during scans and party ends".

### Task 4: Seating

**Files:**
- Modify: `bot/trust.py` (`Evidence`, `place`, `placements`)
- Test: `tests/test_trust.py`, `tests/test_trust_db.py` (or wherever `placements` is tested)

**Interfaces — Consumes:** `cleanup_passes.proven`, `DB.cleanup_passes`.
**Produces:** `Evidence.passes: dict[int, int] | None = None` (a default, so existing constructors keep working).

In `place`, when `eff != "high"` and `ev.passes is not None`:
- Cap: `logs = min(logs, c)` for the first cleanup `c < logs` that is not `proven(c, ev.shown, ev.kills, ev.passes.get(c, 0), cfg)`.
- Steps: only unproven cleanups in `_roadblocks` add to `k`, and only those can be named in `why`.
- `why` when capped: `f"{name} passed {n}/{N}, "` in front of the band text, instead of `"past {name}, "`.

When `ev.passes is None`, v2 behaviour is unchanged. In `placements`, read
`db.cleanup_passes(list(lids.values()), run["fight_id"], progpoints.fingerprint(doc))` once. Pass `passes` only when the
logs come from FFLogs (`shown.get(did) is not None`); otherwise None.

- [ ] **Step 1: Write the failing tests** in `tests/test_trust.py`, on the existing `CPS` (Nails = 5, cleanup), claim 9:
  - `test_an_unproven_cleanup_caps_the_logs`: `fresh(6)` with passes `{5: 1}`, medium gives `(ready, max) == (5, 6)`
    and `why == "Nails passed 1/3, medium trust"`.
  - `test_a_proven_cleanup_costs_no_step`: logs 4, passes `{5: 3}`, medium gives `(5, 6)`. The v2 result for the same
    input (passes None) is `(5, 5)`; assert both.
  - `test_distance_proves_a_cleanup`: `fresh(8)` with passes `{}`, medium gives `(9, 9)`.
  - `test_a_clear_proves_every_cleanup`: `fresh(6, kills=1)` with passes `{}`, medium gives the same as passes `{5: 3}`.
  - `test_high_trust_ignores_the_cap`: `fresh(6)` with passes `{5: 0}`, high gives the same as passes None.
  - `test_unknown_passes_keep_v2`: `fresh(6)` with passes None, medium gives `(7, 8)`.
  - `test_low_trust_is_capped_too`: `fresh(6)` with passes `{5: 1}`, low gives `(5, 5)`.
  - Placements test, next to the file's existing placements tests: a stored pass count under the current fingerprint
    caps the player. The same count under another hash does not.
- [ ] **Step 2: Run** `uv run pytest tests/test_trust.py tests/test_trust_db.py -q -n0`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_trust.py tests/test_trust_db.py tests/test_trust_score.py tests/test_solver_io.py -q -rs`.
  Expected: PASS, with the solver tests run, not skipped.
- [ ] **Step 5: Commit** "Cleanup passes: seat players at the first unproven cleanup".

### Task 5: Remove the consistent mode; show passes in `/debug score`; docs

**Files:**
- Modify:
  - `bot/progscore.py`: remove `MODES`, `cleanup_report`, `failed_cleanup_points`, `effective_highest`, `cleanup_lines`
    and `_next_point`. `store_reached` uses `state.get("highest")` and writes mode `"normal"`.
  - `bot/progpoints.py`: remove `tag_report`.
  - `bot/prog_lookup.py:87`: drop `state["tags"]`.
  - `bot/handlers.py`: `_score_summary` and `debug_score` lose the `mode` parameter.
  - `bot/commands.py`: `/debug score` loses its `mode` option.
  - `bot/config.py`: drop `prog_mode`.
  - `docs/feedback-and-scoring.md` (lines ~197 and ~224), `README.md` (settings list).
- Test: `tests/test_progscore.py` (delete the consistent-mode tests: lines 28, 69-97, 258-275, 318-342; keep the
  rest), `tests/test_debug_tools.py`.

`_score_summary(db, doc, state, name, lodestone_id, fight_id)` shows `Highest: <point>` and then one line per cleanup
point: `"<phase> <name>: passed N/3"`, with `"(proven)"` added for a cleanup proven by a clear or by distance, and
`"not counted yet"` when the passes are unknown.

- [ ] **Step 1: Write the failing test** `test_progscore.py::test_debug_score_shows_cleanup_passes`. Store 2 passes
  for Gaols, run `debug_score` (no mode argument), and assert `"Gaols: passed 2/3"` is in the reply.
- [ ] **Step 2: Run** it. Expected: FAIL (`mode` is still required, or the line is missing).
- [ ] **Step 3: Implement** the removals and the new summary. Delete the listed consistent-mode tests.
  `grep -rn "consistent\|prog_mode\|tag_report\|effective_highest" bot tools tests` must show only unrelated hits
  (the rating text).
- [ ] **Step 4: Docs.** In feedback-and-scoring, replace the two-modes paragraph with the pass rule, the proof
  shortcuts and the seating cap. Add the three config keys to the README settings list.
- [ ] **Step 5: Run the whole suite:** `uv run pytest -q -rs`. Expected: all pass, and the solver tests are not
  skipped.
- [ ] **Step 6: Commit** "Cleanup passes: drop the consistent prog mode, show passes in /debug score".
