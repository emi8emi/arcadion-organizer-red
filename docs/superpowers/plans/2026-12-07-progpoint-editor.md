# Prog Point Editor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local editor app in raid-bot that finds and caches public FFLogs pulls, scores prog points against all
of them with the bot's own code, helps find the right cast/aura, and saves `prog_points/<SHORT>.json`; plus a
`buff` condition and working HP data in the bot's scorer.

**Architecture:** The scorer files (`bot/progpoints.py`, `bot/fflogs_api.py`, `bot/prog_scorer.py`) gain the `buff`
condition, HP resources, auras and deaths. A new `tools/progpoint_editor/` package (stdlib HTTP server + one plain-JS
page) uses them: `logs.py` (find/download/cache/budget), `analysis.py` (pure functions over pull dicts), `files.py`
(save), `server.py` (JSON API), `page.html`.

**Tech Stack:** Python 3.11+ standard library (`http.server`, `threading`, `json`), plain JS + canvas, pytest.

**Spec:** `docs/superpowers/specs/2026-12-07-progpoint-editor-design.md`

## Global Constraints

- No new dependencies. Editor code lives in `tools/progpoint_editor/`; nothing there is imported by `bot/`.
- The page has no scoring code: every evaluation goes through `bot/progpoints.py` on the server.
- The server binds `127.0.0.1` only.
- Fights whose files use neither `hp` nor `buff` must cost the bot exactly the FFLogs requests they cost today.
- Existing prog point files and stored scores stay valid: `fingerprint` output for files without `buff` is unchanged.
- Default budget 600 points/hour; stop at 75% of FFLogs' `limitPerHour`; `--ignore-bot-budget` drops both guards.
- Find caps at 2 pulls per report by default. Cache at `.cache/progpoint-editor/<SHORT>/` (git-ignored).
- Save keeps every top-level key of the file it does not edit (`fflogs`, `display_name`, ...), renumbers `idx` by
  list order, writes `json.dumps(..., indent=2, ensure_ascii=False) + "\n"`, and backs up the previous file first.
- Auras whose source actor is a Player or Pet are dropped (DoTs, raid buffs, mitigation).
- Tests never touch the network; no editor test needs PostgreSQL.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

- A pull with no HP/aura data (old cache entry, FFLogs gap): every analysis function returns "no data", never raises.
- Split fights (`"part"` in `fflogs.encounters`): a pull is scored only against its own part's points.
- Budget: a long download crossing the limit stops between requests and reports why; a 429 stops it too.
- Saving a file whose points fail validation writes nothing (no partial file, no backup churn).
- Two browser tabs / a reload mid-download: the job state is server-side and the page re-attaches to it.

---

### Task 1: `buff` condition in the scorer

**Files:**
- Modify: `bot/progpoints.py` (module docstring, `normalize_condition`, `needs`, `condition_time`; delete
  `render_editor` and the docstring paragraph about the JS port, the page it loads no longer exists)
- Test: `tests/test_progpoints.py` (new)

**Interfaces:**
- Produces: condition `{"type":"buff","aura":str|None,"aid":int|None,"target":str|None,"kind":"apply"|"remove",
  "nth":int,"phase":int|None}` (mirrors `cast`: `aura`↔`ability`, `target`↔`source`; Ruling: spec wrote
  `"aura": id|name`, split into `aura`/`aid` like casts so the two read the same).
  Pull key `auras`: `[{"t":float,"aura":str,"aid":int,"target":str,"kind":"apply"|"remove"}]`.
  `needs(doc)` → `{"casts","hp","phases","auras"}`; `phases` also true when a `buff` has `phase`.

- [ ] **Step 1: Write failing tests**

```python
from bot import progpoints as pp

PULL = {"duration": 300, "phases": [{"id": 1, "t": 0}, {"id": 3, "t": 100}],
        "auras": [{"t": 50, "aura": "Woken", "aid": 1001529, "target": "Garuda", "kind": "apply"},
                  {"t": 165, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "apply"},
                  {"t": 170, "aura": "Woken", "aid": 1001529, "target": "Titan", "kind": "remove"}]}

def test_buff_condition_matches_target_and_kind():
    c = pp.normalize_condition({"type": "buff", "aid": 1001529, "target": "titan"})
    assert c == {"type": "buff", "aura": None, "aid": 1001529, "target": "titan", "kind": "apply", "nth": 1, "phase": None}
    assert pp.condition_time(c, PULL) == 165
    assert pp.condition_time({**c, "kind": "remove"}, PULL) == 170

def test_buff_condition_counts_nth_inside_its_phase():
    c = pp.normalize_condition({"type": "buff", "aura": "Woken", "phase": 3})
    assert pp.condition_time(c, PULL) == 165
    assert pp.condition_time({**c, "nth": 2}, PULL) is None      # the remove does not count as an apply

def test_buff_needs_auras_and_a_pull_without_auras_never_fires():
    doc = pp.load_points({"points": [{"name": "Titan woken", "conditions": [{"type": "buff", "aura": "Woken"}]}]})
    assert pp.needs(doc)["auras"] is True
    assert pp.evaluate(doc, {"duration": 10})["highest"] is None

def test_bad_buff_conditions_are_rejected():
    for bad in ({"type": "buff"}, {"type": "buff", "aura": "Woken", "kind": "stack"}, {"type": "buff", "aura": "x", "nth": 0}):
        with pytest.raises(pp.ProgPointError):
            pp.normalize_condition(bad)

def test_fingerprint_of_existing_files_is_unchanged():
    doc = pp.load_points("prog_points/UWU.json")
    assert pp.needs(doc)["auras"] is False
    assert pp.fingerprint(doc) == "<value printed by the current code; capture it before Step 3>"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_progpoints.py -q -n0`. Expected: FAIL (`Unknown condition type 'buff'`).
  Fill in the fingerprint literal from `main`'s code first (`uv run python -c "from bot import progpoints as pp;
  print(pp.fingerprint(pp.load_points('prog_points/UWU.json')))"`).
- [ ] **Step 3: Implement** in `bot/progpoints.py`: `KINDS_AURA = ("apply","remove")`; the `buff` branch of
  `normalize_condition` (needs `aura` or `aid`, `nth >= 1`); `condition_time` for `buff` (same loop as `cast` over
  `pull.get("auras")`, matching `aid` else normalized `aura`, optional normalized `target`, phase windows);
  `needs` adds `"auras"`. Document `buff` in the module docstring.
- [ ] **Step 4: Run** the test file. Expected: PASS. Then `uv run pytest tests/test_prog_map.py tests/test_progscore.py tests/test_prog_lookup.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Prog points: a buff condition (enemy aura applied/removed, nth, phase)"`.

### Task 2: HP, auras and deaths in the download

**Files:**
- Modify: `bot/fflogs_api.py` (`EVENTS_QUERY` gains `$res: Boolean` → `includeResources: $res`;
  `fetch_events(..., resources=False)`, `fetch_windows(..., resources=False)`; `build_fight(..., need_auras=False,
  need_deaths=False)`), `bot/prog_scorer.py` (`ALL` gains `"auras": True`; `build_pull` passes `need_auras`)
- Test: `tests/test_fflogs_download.py` (new)

**Interfaces:**
- Consumes: Task 1's `auras` shape and `needs()["auras"]`.
- Produces: `build_fight` result gains `"auras"` (when `need_auras`) and `"deaths": [{"t","name"}]` (when
  `need_deaths`); HP series carry `"add": bool` (series below 5% of the biggest max, only present with
  `all_enemies=True`). `DamageDone` is requested with `res=True`; Casts/Buffs/Deaths with `res=False`.

- [ ] **Step 1: Write failing tests** with a `FakeClient` whose `query(graphql, variables)` returns canned pages by
  `variables["dt"]` and records the variables:
  - `test_hp_events_ask_for_resources_and_build_a_series`: DamageDone page with `targetResources`
    `{hitPoints: 500, maxHitPoints: 1000}` → `hp[0]["points"] == [[t, 50.0]]`; the recorded DamageDone call has
    `res is True`, the Casts call `res is False`.
  - `test_auras_keep_enemy_sourced_and_drop_player_sourced`: Buffs events `applybuff` Woken from source -1 on
    Titan (kept, kind apply), `removebuff` (kept, kind remove), `applydebuff` Chain Stratagem from a `Player`
    actor (dropped), `refreshbuff` (dropped).
  - `test_deaths_are_friendly_deaths_with_names`.
  - `test_nothing_extra_is_downloaded_when_not_needed`: `build_pull(client, …, need={"casts":True,"hp":False,
    "phases":False,"auras":False})` makes only the Casts request.
- [ ] **Step 2: Run** `uv run pytest tests/test_fflogs_download.py -q -n0`. Expected: FAIL.
- [ ] **Step 3: Implement.** Auras: one `Buffs` and one `Debuffs` fetch with hostility `Enemies`; keep event types
  `applybuff/applydebuff` → `apply`, `removebuff/removedebuff` → `remove`; drop when the source actor's `type` is
  `Player` or `Pet`; `aura` name from `abilities`, `target` from actors. Deaths: `Deaths`/`Friendlies`, type `death`.
- [ ] **Step 4: Run** the new tests plus `tests/test_prog_lookup.py tests/test_prog_map.py tests/test_apicost.py`. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "FFLogs download: HP via includeResources (hp conditions could never fire), enemy auras, deaths"`.

### Task 3: Finding, downloading and caching pulls

**Files:**
- Create: `tools/__init__.py`, `tools/progpoint_editor/__init__.py`, `tools/progpoint_editor/logs.py`
- Modify: `.gitignore` (add `.cache/`)
- Test: `tests/test_progpoint_editor_logs.py`

**Interfaces:**
- Consumes: `fflogs_api.fetch_meta`, `build_fight(all_enemies=True, need_auras=True, need_deaths=True)`,
  `prog_scorer.fetch_phases`.
- Produces:
  - `class BudgetExceeded(Exception)`; `class Budget(limit=600, ignore_bot=False, clock=time.time)` with
    `record(cost, spent_this_hour=None, limit_per_hour=None)`, `spent() -> float` (rolling hour),
    `check() -> None` (raises `BudgetExceeded` with a readable reason).
  - `class MeteredClient(client, budget)`: `query(graphql, variables)` calls `budget.check()`, appends
    `rateLimitData { pointsSpentThisHour limitPerHour currentRequest }` before the final `}`, records, strips it.
  - `class Cache(root: Path, short: str)`: `key(code, fight) -> "code#fight"`, `has`, `get`, `put(pull)`,
    `drop(key)`, `all() -> list[dict]`, `backup_dir -> Path`.
  - `@dataclass FindSpec(kind="kills"|"wipes"|"both"="both", ended_in: int|None=None, per_report=2,
    min_seconds=0, want=20, max_pages=10)`.
  - `targets_of(raw_doc) -> list[tuple[int encounter, int zone]]`, `difficulty_of(raw_doc) -> int`.
  - `find_pulls(client, raw_doc, spec, skip: set[str]) -> list[dict]` — candidates
    `{"key","code","fight","encounterID","kill","lastPhase","fightPercentage","seconds","url"}` from
    `reportData.reports(zoneID, limit: 25, page)` for each zone; skips `skip` keys.
  - `download_pull(client, code, fight_id, metas: dict) -> dict` — the pull dict (`build_fight` + `phases`,
    `lastPhase`, `fightPercentage`, `label`, `url`).
  - `parse_report_url(text) -> tuple[str, int|None]` (wraps `fflogs_api.parse_report_ref`).

- [ ] **Step 1: Write failing tests** (fake client with canned `reports` pages):
  `test_find_keeps_only_this_fights_encounters_and_difficulty`, `test_find_filters_kills_wipes_and_ended_in_phase`,
  `test_find_caps_pulls_per_report_and_stops_at_want`, `test_find_skips_cached_keys`,
  `test_cache_round_trip_and_cached_pull_is_not_downloaded_again`,
  `test_budget_blocks_above_own_limit_and_above_75_percent_of_fflogs`,
  `test_ignore_bot_budget_only_stops_on_fflogs_refusal` (429 `FFLogsError` still propagates),
  `test_metered_client_strips_rate_limit_data`.
- [ ] **Step 2: Run** `uv run pytest tests/test_progpoint_editor_logs.py -q -n0`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `logs.py`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Prog point editor: find public pulls, download, cache, FFLogs budget"`.

### Task 4: Analysis over cached pulls

**Files:**
- Create: `tools/progpoint_editor/analysis.py`
- Test: `tests/test_progpoint_editor_analysis.py`

**Interfaces:**
- Consumes: `progpoints.load_points/evaluate/point_time`; pull dicts from Task 3.
- Produces:
  - `part_doc(doc, raw_doc, encounter) -> dict` (same rule as `prog_map._part_doc`, from the raw `fflogs` block).
  - `score(doc, raw_doc, pulls) -> {key: {idx: t}}`.
  - `groups(pulls, scores, by=None|int) -> dict[str, list[key]]` — `None`: `{"clears", "wipes"}`;
    `k`: `{"reached #k", "not #k"}`.
  - `point_summary(doc, pulls, scores, grps) -> list[{"idx","hits":{group:[n, of]},"min","max","early"}]`.
  - `hp_at(pull, enemy: str|None, t) -> float|None` (last sample at or before t; `None` enemy = biggest series).
  - `cast_table(pulls, grps, text="") -> list[row]`, `aura_table(pulls, grps, text="") -> list[row]`;
    row = `{"src"|"target","name","aid","kind","in":{group:[n, of]},"max_per_pull","score",
    "occ":[{"nth","phase","median","spread","n"}]}`; `score` = largest difference in presence share between
    groups; rows sorted by score desc, then name. `occ.median/spread` are seconds since the phase start
    (spread = max − min), `nth` counted inside the phase exactly as `progpoints.condition_time` counts.
  - `condition_for(row, occ) -> dict` — the `cast`/`buff` condition a click creates.

- [ ] **Step 1: Write failing tests** with small hand-built pulls:
  `test_score_uses_part_points_for_split_fights`, `test_groups_by_kill_and_by_point`,
  `test_point_summary_counts_per_group_and_early_fires`, `test_hp_at_picks_enemy_or_biggest_and_none_without_data`,
  `test_cast_table_ranks_a_group_only_cast_first` (Landslide 11121 in all clears, none in wipes → first row,
  score 1.0), `test_cast_table_occurrence_timing_is_relative_to_phase`,
  `test_aura_table_counts_targets_separately`, `test_condition_for_round_trips_through_condition_time`
  (the condition built from a row's occurrence fires at that occurrence's time in each pull).
- [ ] **Step 2: Run** `uv run pytest tests/test_progpoint_editor_analysis.py -q -n0`. Expected: FAIL.
- [ ] **Step 3: Implement** `analysis.py`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Prog point editor: scoring all pulls, groups, cast and aura tables"`.

### Task 5: Saving files

**Files:**
- Create: `tools/progpoint_editor/files.py`
- Test: `tests/test_progpoint_editor_files.py`

**Interfaces:**
- Produces: `load_raw(path) -> dict`; `save_points(path: Path, edited: dict, backup_dir: Path, now: datetime)
  -> dict` (the written document). `edited` carries `encounter, encounter_id, encounter_name, points, tag_rules`;
  points keep list order. Raises `progpoints.ProgPointError` before touching disk when invalid.

- [ ] **Step 1: Write failing tests:** `test_save_keeps_fflogs_and_display_name`, `test_save_renumbers_idx_by_order`,
  `test_save_writes_two_space_json_with_unicode_and_newline`, `test_save_backs_up_previous_file`,
  `test_invalid_points_write_nothing` (file and backup dir unchanged), `test_empty_tag_rules_are_omitted`.
- [ ] **Step 2: Run** `uv run pytest tests/test_progpoint_editor_files.py -q -n0`. Expected: FAIL.
- [ ] **Step 3: Implement.** Point output order of keys: `phase, name, mode, conditions, tags, idx` (as today's files).
  Write via a temp file + `os.replace`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Prog point editor: save prog point files safely"`.

### Task 6: Server and command line

**Files:**
- Create: `tools/progpoint_editor/server.py`, `tools/progpoint_editor/__main__.py`
- Test: `tests/test_progpoint_editor_server.py`

**Interfaces:**
- Consumes: Tasks 3–5.
- Produces: `class App(short, points_path, cache, client, budget)`; `make_server(app, port=0) -> ThreadingHTTPServer`.
  JSON API (all bodies/answers JSON):
  - `GET /` → `page.html`; `GET /api/state` → `{short, doc (normalized, list order), raw_meta (encounter ids,
    phases names), pulls: [summary], budget: {spent, limit, ignore_bot}, job}`
  - `POST /api/evaluate {doc, by?, enemy?}` → `{error?|scores, groups, summary, hp: {key: {idx: pct}}}`
  - `GET /api/pull?key=` → full cached pull
  - `POST /api/casts {doc?, by?, text?, kind:"casts"|"auras"}` → rows
  - `POST /api/find {spec}` → candidates; `POST /api/download {keys|url}` → starts the background job;
    `GET /api/progress` → `{running, done, total, current, error, spent}`; `POST /api/cancel`;
    `POST /api/drop {keys}`
  - `POST /api/save {doc}` → `{ok, path}` or `{error}` (400)
  Unknown path → 404; handler exceptions → 500 with the message. Only one download job at a time (409 otherwise).
  `__main__`: `python -m tools.progpoint_editor SHORT [--port N] [--no-browser] [--budget N]
  [--ignore-bot-budget]`; reads `.env` via `fflogs_api._load_env`; points path `prog_points/<SHORT>.json`
  (exits with a message if missing or credentials absent); prints the URL; opens the browser unless told not to.

- [ ] **Step 1: Write failing tests** (server on port 0 in a thread, fake client, tmp cache/points):
  `test_state_lists_cached_pulls_and_budget`, `test_evaluate_reports_errors_for_invalid_points`,
  `test_evaluate_returns_group_summary_and_hp`, `test_download_job_fetches_only_uncached_and_reports_progress`,
  `test_second_download_while_running_is_409`, `test_save_writes_file`, `test_unknown_path_is_404`,
  `test_page_only_calls_endpoints_the_server_has` (regex `/api/[a-z]+` over `page.html` ⊆ handled routes; this test
  goes green once Task 7 creates the page; until then it is marked `xfail(strict=True)` and Task 7 removes the mark).
- [ ] **Step 2: Run** `uv run pytest tests/test_progpoint_editor_server.py -q -n0`. Expected: FAIL.
- [ ] **Step 3: Implement** `server.py` and `__main__.py`.
- [ ] **Step 4: Run.** Expected: PASS (page test xfail).
- [ ] **Step 5: Commit** `git commit -m "Prog point editor: local JSON server and command line"`.

### Task 7: The page

**Files:**
- Create: `tools/progpoint_editor/page.html`
- Modify: `tests/test_progpoint_editor_server.py` (drop the xfail mark)

**Interfaces:**
- Consumes: Task 6's API only.

Layout (dark theme like the old editor): top bar (fight, save, budget meter / ⚠ banner when ignoring the bot's
budget, unsaved marker); left: points list (old editor's features: name, phase, all/any, tags, tag rules,
reorder, delete, inline condition editing incl. `buff` and `kill`, "new point" / "add to selected"), per-point
"clears 12/12 · wipes 3/24", ⚠ early, HP column with enemy picker; centre tabs: **Logs** (find form, candidates
with FFLogs links and checkboxes, paste URL, progress bar + cancel, cached list with drop), **Casts** and
**Auras** (tables from `/api/casts`, group selector "clears/wipes" or "split by point #k", text filter, click row or
occurrence → pending condition), **Grid** (pulls × points, click cell → timeline at that time), **Timeline**
(one pull: cast rows, every enemy HP line with legend, deaths, phase lines, point flags; click cast / HP line of
an enemy / axis / phase line → pending condition).

Performance rules: the timeline canvas is viewport-sized and redrawn only on scroll, zoom or data change, with an
absolutely positioned overlay canvas for the hover line; `/api/evaluate` is called debounced (300 ms) after edits;
lists are re-rendered only when their data changes. Unsaved work is mirrored to `localStorage` per fight and offered
back on load when it differs from the file.

- [ ] **Step 1:** Remove the xfail mark; run `uv run pytest tests/test_progpoint_editor_server.py -q -n0`. Expected: FAIL (no page).
- [ ] **Step 2: Build** `page.html`.
- [ ] **Step 3: Run** the server tests. Expected: PASS.
- [ ] **Step 4: Manual check** against real FFLogs: `uv run python -m tools.progpoint_editor UWU`; find 10 clears and
  10 Titan wipes; confirm the Casts tab grouped "split by point" shows Landslide 11121 near the top, the Auras tab
  shows Woken on Titan, an Ifrit HP click makes `hp` for Ifrit, scrolling a 13-minute pull stays smooth, and
  saving produces a file whose `git diff` only shows intended changes (revert it afterwards).
- [ ] **Step 5: Commit** `git commit -m "Prog point editor: the page (logs, casts, auras, grid, timeline)"`.

### Task 8: Docs

**Files:**
- Modify: `README.md` (a "Prog point editor" section: start command, flags, cache, budget), `CLAUDE.md` (one line in
  Commands; Architecture "FFLogs prog map" bullet mentions the `buff` condition and that the scorer files are the
  bot's own), `docs/feedback-and-scoring.md` if it lists condition types.

- [ ] **Step 1:** Write the docs.
- [ ] **Step 2: Run** the whole suite `uv run pytest -q`. Expected: PASS (solver tests may skip in the worktree).
- [ ] **Step 3: Commit** `git commit -m "Docs: prog point editor, buff condition"`.
