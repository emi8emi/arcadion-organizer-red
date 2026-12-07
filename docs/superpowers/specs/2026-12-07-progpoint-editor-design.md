# Prog point editor (local app) — design

## Why

Emi builds the `prog_points/<SHORT>.json` files by hand with a proof-of-concept editor (a generated, self-contained
HTML page in the separate `fflogs-extract` folder). Three things cost the most time:

1. **Finding the right cast.** Many points are "the Nth cast of X", and the obvious cast is often wrong: in UWU
   "Nails" was the nails *spawning* (everyone alive gets it) instead of all four nails dying (4th Infernal Surge), and
   "Titan Gaols" was the gaols spawning instead of Titan waking (awakened Landslide, id 11121).
2. **Checking a point against many pulls.** A point has to fire in clears, fire in the right wipes and *not* fire in
   wipes that failed the mechanic. Today that is one pull at a time.
3. **Getting logs.** Finding report codes by hand is slow and often yields the wrong fights.

The old page is also laggy, it can never show HP (the download never asks FFLogs for it), and its JS copy of the
scoring code has already drifted from the bot's (`kill`, `display_name`).

Most enrage points need "cast + enemy HP ≤ x%" (every UWU enrage except arguably Ultima's), so per-enemy HP must work.

## Goals

- A local editor, started from raid-bot, that finds and downloads public logs itself, caches them, and lets Emi
  build and check points against dozens of pulls at once.
- Scoring uses the bot's own `bot/progpoints.py` (no JS copy), so the editor and the bot can never disagree.
- Saves straight into `prog_points/<SHORT>.json`, keeping keys the editor does not edit (`fflogs`, `display_name`,
  `encounter_id`, ...).

## Non-goals / anti-goals

- Not part of the bot or the dashboard: no Discord, no database, no login. Runs only on Emi's machine.
- **Anti-goal:** spending the bot's FFLogs budget by accident. The editor shares the client id with the bot (3600
  points/hour). By default it keeps well clear of the bot; `--ignore-bot-budget` lifts that guard on purpose, because
  building a fight's file can matter more than the bot's lookups for that hour.
- Not changing UWU's points here. That is a separate follow-up that this tool makes easy.

`bot/progpoints.py`, `bot/prog_scorer.py` and `bot/fflogs_api.py` were copies from `fflogs-extract`; Emi made them
regular bot files (2026-12-07), so they are changed directly and the editor shares them with the bot.

## Approaches considered

- **A. Local editor app (chosen).** A small Python server on localhost plus one page. Finds logs, caches pulls,
  scores in Python, saves the file. Only runs while started.
- B. Rewrite the generated single-file page: faster and nicer, but logs are still picked up front, it needs a JS copy
  of the scorer (drift), and every change means regenerating.
- C. A dashboard page: always available and shareable, but Svelte + login work, far more effort; no dashboard work
  unless asked.

Emi picked A.

## Design

### Running it

`uv run python -m tools.progpoint_editor UWU` from raid-bot (`tools/progpoint_editor/`, a new top-level folder,
not copied into the Docker image). Reads `FFLOGS_CLIENT_ID/SECRET` from `.env`, opens `prog_points/UWU.json`, binds
`127.0.0.1` on a free port and opens the browser. `--port`, `--no-browser`, `--budget` (points per hour, default 600).
Standard library only (`http.server`, `json`, `threading`), plus what raid-bot already has.

### Getting logs (pain point 3)

- **Find:** a form with "clears / wipes", "ended in phase" (any or a phase of the file), "at most N per report"
  (default 2, for variety), "minimum length", and how many to find. The server pages through
  `reportData.reports(zoneID)` for every zone in the file's `fflogs.encounters` and keeps fights whose
  `encounterID` is one of the file's encounter ids and whose difficulty matches. This is the cheap part (about 1 point
  per page of 25 reports). Results show as a list (report, fight, length, last phase, boss %, kill) with FFLogs links;
  Emi ticks the ones to download (all ticked by default).
- **Add by link:** paste a report URL (`…/reports/CODE#fight=9`, or a whole report for all its pulls of this fight).
- **Download:** per pull: report meta (once per report), enemy casts, phases, and enemy HP from `DamageDone` events
  with `includeResources: true` (the missing piece in the old tool), every enemy series kept (adds too, flagged), plus
  friendly deaths and enemy auras. Runs in a background thread with a progress bar and can be cancelled. Uses the
  bot's own `fflogs_api.build_fight`, extended for this: HP events ask for `includeResources: true` (without it FFLogs
  sends no HP, so `hp` conditions can never fire in the bot today: fixed for the bot too), and new opt-in
  `need_auras` / `need_deaths` flags. The bot's scorer asks for HP and auras only when a fight's file uses `hp` /
  `buff` conditions (`progpoints.needs`), so fights that use neither cost the same as now.
- **Cache:** `.cache/progpoint-editor/<SHORT>/<code>_<fight>.json` (git-ignored). A cached pull is never downloaded
  again; the page lists cached pulls and can drop some.
- **Budget:** every request carries `rateLimitData { currentRequest }` (as `prog_map.CostMeter` does); the tool keeps
  its own rolling-hour total and refuses to start new downloads above `--budget`, and also stops when FFLogs' own
  `pointsSpentThisHour` passes 75% of the limit. `--ignore-bot-budget` drops both guards (the page shows a warning
  banner while it is on) and only stops when FFLogs itself refuses (HTTP 429). The page shows "spent N / budget".

### Checking against many pulls (pain point 2)

The server scores the current (unsaved) points against every cached pull with `progpoints.evaluate` on each change
(debounced). A fight FFLogs splits into parts (`"part"` in `fflogs.encounters`) is scored the way the bot does it:
each pull only against its own part's points (`prog_map._part_doc`). The page shows:

- **Per point:** "fires in 12/12 clears, 3/24 wipes", time range, the ⚠ "fires before the previous point" count, and
  an optional **HP column**: pick an enemy (e.g. Ifrit) and see its HP% at the moment the point fired, per pull.
- **A pull × point grid:** one row per pull (clears first, then wipes by how far they got), one column per point,
  cells showing the time it fired or blank. Clicking a cell opens that pull's timeline at that moment.
- **Groups:** clears / wipes by default; "split by point #k" groups pulls by whether point k fired, which is what
  showed that Titan woke in every pull that reached Bits.

### Finding the right cast (pain point 1)

- **Cast table** across all cached pulls, one row per (source, ability id, cast/begincast): how many pulls it appears in
  per group (e.g. "in 24/24 woken, 0/1 not"), how many times per pull, and per occurrence (nth, inside its phase)
  the median time since phase start and its spread. Sortable; default sort is "most different between the groups",
  which is how Infernal Surge #4 and Landslide 11121 stand out. Text filter on ability / source.
- Clicking a row (or one occurrence) makes a pending condition (`cast`, aid, kind, nth, phase), exactly what the
  old editor's timeline click produced.
- **Timeline** of one pull for context: casts in rows, every enemy's HP line, phase lines, deaths, and the points as
  flags. Clicking an HP line makes an `hp` condition **for that enemy** at that HP. Clicking the axis makes a `time`
  condition, a phase line a `phase` condition. A `kill` condition is a button.
- Performance: the canvas is only as wide as the visible area and redraws on scroll/zoom; hover is a separate
  overlay layer, so moving the mouse never redraws the timeline; lists are rebuilt only when their data changes.

### Buffs and debuffs (new condition type)

A new condition `{"type": "buff", "aura": <id>|"name", "target": name|null, "kind": "apply"|"remove", "nth": 1,
"phase": n|null}`: the time the Nth matching aura was applied to (or removed from) an enemy, counted like casts.
Titan's gaols become `buff Woken on Titan` instead of a stand-in cast. Pulls carry `auras`: enemy buffs and debuffs
(`Buffs` / `Debuffs`, hostility `Enemies`), keeping only auras not applied by players' own actions (DoTs, raid
debuffs such as Chain Stratagem, mitigation like Reprisal are dropped: an aura counts if its source is not a player
or pet). The bot's scorer must understand it too (evaluation in `bot/progpoints.py`, download in the scorer only when
a fight's file uses `buff`), with the same validation and the Python/JS split gone (the page has no evaluator).

**Aura table**, like the cast table: every enemy aura across cached pulls with its presence per group (e.g. "Woken on
Titan: 24/24 reached Bits, 0/14 wiped in Titan") and timing per occurrence; clicking a row makes a `buff` condition.

### Editing and saving

- The points list keeps the old editor's features: name, phase, all/any, tags, tag rules, reorder, delete,
  conditions edited inline, "new point" / "add to selected point".
- **Save** sends the document to the server, which validates it with `progpoints.load_points` (errors shown inline),
  renumbers `idx` by list order, merges it over the raw file (so `fflogs` and other keys survive) and writes
  `prog_points/<SHORT>.json` with the same 2-space JSON style. Before writing it keeps the previous version as
  `.cache/progpoint-editor/<SHORT>/backup-<time>.json`. A note says the bot re-syncs fights on its next start and that
  changing a condition re-scores stored progress for that fight.
- Unsaved changes are kept in the browser (localStorage) so a reload does not lose work.

### Pieces

- `tools/progpoint_editor/__main__.py` — arguments, server start, browser.
- `tools/progpoint_editor/server.py` — HTTP handler: `GET /` (page), `GET /api/state`, `POST /api/evaluate`,
  `GET /api/pull/<id>`, `POST /api/casts`, `POST /api/find`, `POST /api/download`, `GET /api/progress`,
  `POST /api/save`.
- `tools/progpoint_editor/logs.py` — finding pulls, downloading one pull, budget meter, cache.
- `tools/progpoint_editor/analysis.py` — scoring all pulls, the grid, HP-at-point, the cast and aura tables, group split.
  Pure functions over pull dicts, so they are tested without FFLogs.
- `tools/progpoint_editor/page.html` — the page (plain JS, no build step).

### Tests

`tests/test_progpoint_editor.py`, no network (a fake FFLogs client returning canned pages):
the finder filters by encounter/difficulty/kill/phase and caps per report; a pull is downloaded once (cache hit costs
nothing); the budget stops downloads; the cast table counts occurrences per group and ranks a group-only cast first;
HP-at-point picks the right enemy; save validates, keeps `fflogs`/`display_name`, renumbers `idx`, writes a backup;
the server's API answers with a fake store. One check that the page's HTML references only endpoints the server has.

## Left to the builder

Exact layout and styling of the page (keep the old editor's dark look), sorting details, how the HP column's enemy
is picked (default: the enemy with the most HP in that point's phase), default find sizes.

Calls made without asking (say if any is wrong): the 600 points/hour default budget; at most 2 pulls per report when
finding; the cache under `.cache/` in raid-bot; a backup on every save; auras from players are left out of the aura
table and the `buff` condition.
