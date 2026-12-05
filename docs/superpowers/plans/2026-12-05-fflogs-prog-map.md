# FFLogs Prog Map Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every verified character, store the furthest checkpoint reached on every fight that has a prog point file (all ultimates, every expansion, plus the AAC Heavyweight savage tier), cheaply and cached by Lodestone id.

**Architecture:** A new `bot/prog_map.py` runs the lookup: kills from `encounterRankings` (lifetime), then, only for uncleared fights, the cheap report list (newest 500), pulls of reports in those fights' zones, and the best pull evaluated against the fight's prog point file (from list data, or the pull's casts for cast-based files). Results go to two new tables keyed by Lodestone id; a player's reach is computed from currently linked characters. `prog_queue.py` runs it as `register`/`refresh` jobs behind an hourly budget guard.

**Tech Stack:** Python 3.11+, discord.py, psycopg (via `bot/pg.py`, `?` placeholders), PostgreSQL migrations in `dashboard/server/app/migrations/`, pytest with FFLogs fakes.

**Spec:** `docs/superpowers/specs/2026-12-05-fflogs-prog-map-design.md`

## Global Constraints

- Never modify `bot/prog_scorer.py`, `bot/progpoints.py`, `bot/fflogs_api.py`; wrap them.
- All SQL lives in `bot/db.py`. Timestamps are UTC ISO-8601 TEXT, flags INTEGER 0/1.
- Migration `0018_prog_map.sql`, additive only; `REQUIRED_SCHEMA_VERSION = 18` in `bot/db.py`.
- Selected prog (`players.prog_index`) is never changed by any of this.
- Stored progress only goes up: `cleared`, `best_*` (by `best_phase_abs`, then lower `best_boss_pct`), `checkpoint_idx`.
- `recentReports`: `limit` ≤ 100, `page` 1–5. Report fights are read 10 reports per query (complexity limit 50,000).
- Config defaults (in `bot/config.py` DEFAULTS): `prog_cache_days` 30, `prog_refresh_days` 7, `prog_register_budget_share` 0.5, `prog_party_budget_share` 0.9, `prog_best_pull_candidates` 5.
- The export's `verified_prog`, the solver, the party-end lookup algorithm and the web dashboard are unchanged.
- Tests that sync prog point files use a tmp folder with the files they need (the autouse fixture points the DB at `tests/fixtures/prog_points`).

## Review Focus

1. TEA/DSR intermissions: a pull whose `lastPhaseAsAbsoluteIndex` is 1 on TEA must reach "Intermission: Limit Cut" (phase id 2), not "P2". Test in Task 2.
2. Same character name on another world in a report: the pull must not count. Test in Task 3.
3. A character FFLogs does not know (`character` null) or `hidden`: the job finishes `done` with no progress rows and no exception. Test in Task 3.
4. A report the list returns but whose `report` comes back null (private/archived) or with `zone` null: null is skipped, zone-null reports are read. Test in Task 3.
5. M12S: a door kill without a Lindwurm II kill is not "cleared", and a Lindwurm II pull counts every door point as reached. Test in Task 2.

---

### Task 1: Schema and storage

**Files:**
- Create: `dashboard/server/app/migrations/0018_prog_map.sql`
- Modify: `bot/db.py` (`REQUIRED_SCHEMA_VERSION`, new methods next to the prog job methods ~line 885)
- Modify: `bot/characters.py:delete_character`
- Test: `tests/test_prog_map_db.py`

**Interfaces:**
- Produces (all on `DB`):
  - `upsert_progress(lodestone_id: str, fight_id: int, row: dict, now: datetime) -> None` — `row` keys: `kills, cleared, best_report, best_fight_id, best_encounter, best_phase, best_phase_abs, best_intermission, best_boss_pct, best_at_utc, checkpoint_idx`; applies only-goes-up per field group; `kills` takes the max.
  - `progress_of(lodestone_id: str) -> dict[int, Row]` (by fight_id)
  - `player_reach(discord_id) -> dict[int, Row]` — best row per fight over characters currently linked (join `characters.lodestone_id`); best = cleared, then `checkpoint_idx`, then `best_phase_abs`, then lower `best_boss_pct`.
  - `character_scan(lodestone_id) -> Row | None`; `save_scan(lodestone_id, fflogs_id, newest_report_start: float | None, now) -> None` (clears `unlinked_utc`)
  - `mark_unlinked_if_orphaned(lodestone_id, now) -> bool`; `relink_scan(lodestone_id) -> bool` (clears `unlinked_utc`; False if no scan row)
  - `purge_unlinked_progress(cutoff: datetime) -> int`
  - `characters_due_refresh(cutoff: datetime) -> list[Row]` — linked characters whose scan is older than `cutoff` (or missing) and that have no queued `register`/`refresh` job.

- [ ] **Step 1: Write the failing tests** in `tests/test_prog_map_db.py`:
  - `test_progress_only_goes_up`: upsert phase_abs 3 / 40 %, then 2 / 10 % → stays 3 / 40 %; then 3 / 20 % → 3 / 20 %; `cleared` 1 then 0 → 1; `checkpoint_idx` 5 then 4 → 5; `kills` 7 then 3 → 7.
  - `test_player_reach_uses_only_linked_characters`: two characters of player 7 with rows on fight 1 (one cleared); delete the cleared one via `characters.delete_character` → `player_reach(7)[1]["cleared"] == 0`, and `progress_of(<deleted lodestone>)` still has the row; `character_scan(<deleted>)["unlinked_utc"]` is set.
  - `test_purge_removes_only_old_unlinked_rows`: unlinked 31 days ago → purged by `purge_unlinked_progress(NOW - 30 days)`; unlinked 29 days ago and linked rows stay.
  - `test_relink_clears_unlinked`: `relink_scan` returns True and clears `unlinked_utc`; False for an unknown Lodestone id.
  - `test_characters_due_refresh`: scanned 8 days ago → due with cutoff NOW-7d; scanned 1 day ago → not; queued `refresh` job → not.

- [ ] **Step 2: Run** `uv run pytest tests/test_prog_map_db.py -q` — Expected: FAIL (missing methods / tables).

- [ ] **Step 3: Write `0018_prog_map.sql`**: tables `character_progress` (PK `(lodestone_id, fight_id)`, `fight_id` → `fights(id) ON DELETE CASCADE`, columns from the interface plus `checked_utc TEXT NOT NULL`) and `character_scans` (PK `lodestone_id`, `fflogs_id INTEGER`, `scanned_utc TEXT NOT NULL`, `newest_report_start DOUBLE PRECISION`, `unlinked_utc TEXT`); drop and re-add the `prog_jobs.reason` check as `IN ('register', 'party_end', 'refresh')`. No FK to `characters`.

- [ ] **Step 4: Implement the `DB` methods**, bump `REQUIRED_SCHEMA_VERSION` to 18, and call `db.mark_unlinked_if_orphaned(row lodestone_id, now)` from `characters.delete_character` (it needs `now`: add a `now` parameter, default `datetime.now(timezone.utc)`, and pass `ctx.now()` from its callers).

- [ ] **Step 5: Run** `uv run pytest tests/test_prog_map_db.py tests/test_characters.py dashboard/server/tests -q` — Expected: PASS.

- [ ] **Step 6: Commit** `git commit -m "Prog map storage: character_progress and character_scans keyed by Lodestone id"`

---

### Task 2: Fight targets and pull evaluation (no FFLogs)

**Files:**
- Create: `bot/prog_map.py` (first half: pure functions)
- Test: `tests/test_prog_map.py`

**Interfaces:**
- Consumes: `progscore.load_doc`, `progscore.checkpoints_match`, `progpoints.evaluate`.
- Produces:
  - `@dataclass Target: fight_id: int; short: str; doc: dict; encounters: list[tuple[int, int, str | None]]  # (id, zone, part)`; `difficulty: int`; property `zones -> set[int]`; property `final_encounters -> set[int]` (the last part's id for split fights, else all ids); property `cast_based -> bool` (any `cast` condition).
  - `load_targets(ctx) -> list[Target]` — fights from `ctx.db.fights()` whose file loads, whose checkpoints match, and whose raw JSON has an `fflogs` block.
  - `rank_key(pull: dict) -> tuple` — `(lastPhaseAsAbsoluteIndex or 0, -(fightPercentage or 100))`.
  - `summary_checkpoint(target: Target, pull: dict) -> int | None` — evaluates the doc on a pull built from list data (below); for a split fight only the points of the pull's part are evaluated and every point of earlier parts counts as reached.
  - `clear_idx(target) -> int` — idx of the `Clear` point.

Synthesized pull for `progpoints.evaluate`: `{"duration": (endTime - startTime)/1000, "kill": kill, "phases": [{"id": i, "t": i} for i in 1..(lastPhaseAsAbsoluteIndex + 1)], "hp": [{"name": "boss", "max": 1, "points": [[0, 100.0], [duration, fightPercentage]]}], "casts": []}`. The `hp` series is added only for fights whose points have no `phase` conditions (single-phase savage). Cast conditions never fire on it.

- [ ] **Step 1: Write the failing tests** (`targets(tmp_path, *names)` helper copies the named real files into tmp_path, syncs them with `progscore.sync_fights`, and sets `ctx.cfg["prog_points_dir"]`):
  - `test_targets_come_from_prog_point_files`: UWU + TEA + M12S → three targets; UWU encounters `[(1074,59,None),(1061,43,None),(1048,30,None),(1042,23,None)]`, `difficulty == 0`, `cast_based`; M12S `difficulty == 101`, `final_encounters == {105}`, not `cast_based`.
  - `test_tea_intermission_is_reached_by_absolute_index` (Review Focus 1): TEA pull `lastPhaseAsAbsoluteIndex=1` → idx of "Intermission: Limit Cut" (1); abs 5 → idx 5; kill → `clear_idx`.
  - `test_savage_boss_hp_points`: M9S pull 40 % → "Boss < 50%" idx (2); 80 % → 0.
  - `test_m12s_parts` (Review Focus 5): Lindwurm II pull at 60 % → idx 5 (II "Boss < 75%"); door pull at 20 % → 3; door kill → 3 (not Clear); Lindwurm II kill → `clear_idx`.
  - `test_rank_key_prefers_later_phase_then_lower_percent`.

- [ ] **Step 2: Run** `uv run pytest tests/test_prog_map.py -q` — Expected: FAIL (no module `bot.prog_map`).

- [ ] **Step 3: Implement** the interface in `bot/prog_map.py`; read the `fflogs` block with `json.loads(progscore.points_path(ctx.cfg, fight).read_text())`.

- [ ] **Step 4: Run** `uv run pytest tests/test_prog_map.py -q` — Expected: PASS.

- [ ] **Step 5: Commit** `git commit -m "Prog map: fight targets from prog point files, checkpoint from a pull summary"`

---

### Task 3: The scan (FFLogs)

**Files:**
- Modify: `bot/prog_map.py` (second half)
- Modify: `bot/apicost.py` (replace `MeteredLogs` with `CostMeter`; `measure_registration` → `measure_scan`)
- Modify: `bot/handlers.py:~770` (`/debug apicost` calls `apicost.measure_scan`)
- Test: `tests/test_prog_map.py`, `tests/test_apicost.py`

**Interfaces:**
- Consumes: Task 1 `upsert_progress`, `save_scan`, `character_scan`; Task 2 everything; `prog_lookup.score_selected`, `prog_scorer.new_state`, `prog_scorer.record_pull`, `prog_scorer.refresh_highest`, `progscore.store_reached`, `prog_scorer.AsyncBridge`.
- Produces:
  - `class CostMeter:` `__init__(client)`, `async query(graphql, variables) -> dict` (adds `rateLimitData { currentRequest }` before the query's last `}`, strips it from the result, adds `currentRequest.total` to `.total` and to `.by_kind[kind]`), `rate_limit()` passes through. Lives in `bot/prog_map.py`; `apicost` imports it.
  - `@dataclass ScanResult: points: float; by_kind: dict; reports_listed: int; reports_read: int; per_fight: dict[int, dict]` (the stored row per fight_id).
  - `async scan_character(ctx, char: Row, *, persist: bool = True, incremental: bool = False) -> ScanResult`
- Queries (exact fields):
  - kills: aliases `e<id>: encounterRankings(encounterID: <id>, difficulty: <target.difficulty>)` on `character(id: $fflogs_id)`; omit `difficulty` when 0. Cleared ⇔ `totalKills > 0` on any of `final_encounters`. Newest `ranks[].report` (max `startTime`) → `best_report`/`best_fight_id`.
  - list: `recentReports(limit: 100, page: N) { has_more_pages data { code startTime zone { id } } }`, pages 1–5; with `incremental`, stop at the first report with `startTime <= character_scan.newest_report_start`.
  - pulls: `r<j>: report(code: "...") { fights(killType: Encounters) { id encounterID difficulty kill startTime endTime lastPhase lastPhaseAsAbsoluteIndex lastPhaseIsIntermission fightPercentage friendlyPlayers } }`, 10 per query, only for reports whose zone is in an uncleared target's `zones` or is null.
  - presence: `report(code) { masterData { actors(type: "Player") { id name server } } }` for the top `prog_best_pull_candidates` pulls of each uncleared target in `rank_key` order; first pull whose `friendlyPlayers` has an actor with the character's name and server (compare case-insensitively, spaces removed) wins.
- A kill of a final encounter found in the pulls (logs that did not rank) sets `cleared` too.
- Checkpoint per target: cleared → `clear_idx`; else best pull → `summary_checkpoint`; if `cast_based` and the pull's encounter is `doc["encounter_id"]`, score that one pull with `prog_lookup.score_selected` on a fresh state and take the higher of the two. Kills of non-final parts (door) feed `summary_checkpoint` with a synthesized kill pull of that part. When `persist`, write `upsert_progress` for every target, mirror into `prog_scores` with `progscore.store_reached` (state built with `record_pull`), and `save_scan(newest startTime seen)`.

- [ ] **Step 1: Write the failing tests** with a `ScriptedLogs` fake (answers by matching `encounterRankings` / `recentReports` / `fights(` / `masterData` in the query text, appends `rateLimitData.currentRequest.total` = 1, records every query):
  - `test_cleared_everywhere_reads_no_reports`: kills on every target → one rankings query only, every target `cleared`, `checkpoint_idx == clear_idx`, `reports_listed == 0`.
  - `test_uncleared_fight_uses_the_best_pull_the_character_was_in`: TEA uncleared; three reports in zone 59; the top-ranked pull lacks the character, the second has them → `best_report`/`best_fight_id` of the second, `checkpoint_idx` from its phase.
  - `test_same_name_other_world_does_not_count` (Review Focus 2).
  - `test_unknown_or_hidden_character_stores_nothing` (Review Focus 3): `character: None` → `ScanResult` with empty `per_fight`, no rows.
  - `test_null_report_skipped_zone_null_read` (Review Focus 4).
  - `test_incremental_scan_stops_at_last_seen_report`: `newest_report_start` set → list stops there, older codes never read.
  - `test_only_five_pages_are_listed`: fake says `has_more_pages` forever → pages 1..5 requested.
  - `test_unranked_kill_in_reports_counts_as_cleared`: no rankings, a kill of 1076 in a zone-59 report → DSR `cleared`.
  - `test_uwu_best_pull_is_scored_from_casts` (stub `prog_scorer.player_pulls`/`score_pull` like `tests/test_prog_lookup.py::reads`): checkpoint 18 from casts beats the summary's.
  - `test_cost_meter_adds_current_request` in `tests/test_apicost.py`: two queries costing 1.5 and 2 → `.total == 3.5`, result has no `rateLimitData` key.

- [ ] **Step 2: Run** `uv run pytest tests/test_prog_map.py tests/test_apicost.py -q` — Expected: FAIL.

- [ ] **Step 3: Implement** `CostMeter`, `ScanResult`, `scan_character`; switch `apicost` to `CostMeter` and `measure_scan(ctx, char) -> ScanResult` (`persist=False`), and update `apicost.lines` to print points per kind, reports listed/read and per-fight result. Run the blocking cast scoring with `asyncio.to_thread` as `prog_lookup.lookup_fight` does.

- [ ] **Step 4: Run** `uv run pytest tests/test_prog_map.py tests/test_apicost.py tests/test_prog_lookup.py -q` — Expected: PASS.

- [ ] **Step 5: Commit** `git commit -m "Prog map scan: kills first, then only the reports of uncleared fights"`

---

### Task 4: Jobs, budget guard, cache lifecycle

**Files:**
- Modify: `bot/prog_queue.py` (`_register` → `prog_map.scan_character`; `refresh` reason; budget guard; party-end mirror)
- Modify: `bot/app.py` (`reminder_loop`: queue refreshes, purge)
- Modify: `bot/character_handlers.py` (where `enqueue_registration` is called after verify)
- Modify: `bot/config.py` (DEFAULTS from Global Constraints)
- Test: `tests/test_prog_queue.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `async budget_allows(ctx, share: float) -> bool` — `ctx.fflogs.rate_limit()`; True when `spent < share * limit`; True when the call fails or returns None (never block on a broken probe).
  - `enqueue_registration(ctx, char)` — if `ctx.db.relink_scan(char["lodestone_id"])` is True, queue nothing and return None.
  - `queue_refreshes(ctx) -> int` — `characters_due_refresh(now - prog_refresh_days)` → `enqueue_prog_job(..., "refresh", ...)`.
  - `purge_cache(ctx) -> int` — `purge_unlinked_progress(now - prog_cache_days)`.
  - `run_jobs`: `party_end` jobs only while `budget_allows(ctx, prog_party_budget_share)`; `register`/`refresh` only while `budget_allows(ctx, prog_register_budget_share)`; a held job stays queued untouched. `refresh` runs `scan_character(..., incremental=True)`.
  - Every `register`/`refresh` job logs `ScanResult.points` and `by_kind` at INFO (`"FFLogs scan of %s: %.1f points %s"`).
  - `_party_end`: after `store_reached`, `ctx.db.upsert_progress(char lodestone_id, fight_id, {"checkpoint_idx": confirmed_idx}, now)` (other fields absent = unchanged).

- [ ] **Step 1: Write the failing tests** in `tests/test_prog_queue.py`:
  - `test_registration_runs_the_scan` (monkeypatch `prog_map.scan_character`, assert called with `persist=True`).
  - `test_budget_guard_holds_registrations_at_51_percent`: `rate_limit` → (3600, 1836, 600) → `register` job stays queued, `party_end` runs; at 3300 spent the `party_end` job is held too.
  - `test_relink_inside_cache_makes_no_job`: scan row exists, `unlinked_utc` set → `enqueue_registration` returns None, no job, `unlinked_utc` cleared.
  - `test_refreshes_are_queued_weekly_and_run_incrementally`.
  - `test_purge_cache_after_30_days`.
  - `test_party_end_raises_character_progress_checkpoint`.

- [ ] **Step 2: Run** `uv run pytest tests/test_prog_queue.py -q` — Expected: FAIL.

- [ ] **Step 3: Implement**; in `reminder_loop` add `queue_refreshes` and `purge_cache` as two more try/except-isolated steps.

- [ ] **Step 4: Run** `uv run pytest tests/test_prog_queue.py tests/test_prog_map.py tests/test_characters.py -q` — Expected: PASS.

- [ ] **Step 5: Commit** `git commit -m "Prog map jobs: weekly refreshes, hourly budget guard, 30-day cache for unlinked characters"`

---

### Task 5: Showing the map, docs

**Files:**
- Modify: `bot/prog_check.py` (`report_lines` gains the map block)
- Modify: `docs/feedback-and-scoring.md`, `README.md` (Layout: `prog_map.py`; Settings config keys), `CLAUDE.md` (Background work line mentions refresh/purge)
- Test: `tests/test_prog_map.py` or the existing `/feedback prog` test module

**Interfaces:**
- Consumes: `DB.player_reach`, `prog_map.load_targets`.
- Produces: `map_lines(ctx, player_id) -> list[str]` in `bot/prog_check.py` — header `"FFLogs map:"`, one line per target in file order: `"<short>: cleared (×<kills>)"`, or `"<short>: <checkpoint phase> · <checkpoint name> (<boss %>%, <YYYY-MM-DD>)"` with the report link `https://www.fflogs.com/reports/<code>#fight=<id>`, or `"<short>: no logs"`.

- [ ] **Step 1: Write the failing test** `test_feedback_prog_shows_the_map`: player with two linked characters (one cleared TEA, one with a DSR best pull) → the output contains `"TEA: cleared (×3)"` and the DSR line with its link; after unlinking the TEA character the line reads `"TEA: no logs"`. Message stays under 2000 characters with all 11 fights.

- [ ] **Step 2: Run** the test — Expected: FAIL.

- [ ] **Step 3: Implement** `map_lines` and append it in `report_lines`; update the three docs (FFLogs lookups section rewritten from the spec's Design section, costs table included).

- [ ] **Step 4: Run** the full suite in the background: `timeout 900 uv run pytest -q -rs -p no:cacheprovider` — Expected: all pass, no skips.

- [ ] **Step 5: Commit** `git commit -m "/feedback prog shows every fight from FFLogs; docs for the prog map"`

---

### After the tasks

Run `/debug apicost` (bot with `DEBUG_COMMANDS=1`) on Emi Lune - Cactuar, Heya Ko - Cactuar, Minty Chao - Adamantoise and Senbon Zakura - Behemoth and compare with the spec's estimates (~23 points for full clears, ~165 for Senbon).
