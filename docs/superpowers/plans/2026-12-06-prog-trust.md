# Prog Trust Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each exported player carries a trust-based `ready_prog` and `max_prog`; the solver never seats above max
and charges for seats above ready.

**Architecture:** The bot computes trust (events from its own tables plus FFLogs dates) and placement (gap, roadblock,
momentum, rust) in a new `bot/trust.py`, and exports both numbers inside `scores` (outside the fingerprint). The
solver reads them in `compatible_targets`, drops, spread, support and a new `unready` pass-2 weight; `check_draft.py`
re-checks max through the shared helper.

**Tech Stack:** Python 3.11+ / discord.py / PostgreSQL (raid-bot, pytest); Python 3.14 / OR-Tools CP-SAT
(raid-solver, gen_fake → solve → check_draft).

**Spec:** `docs/superpowers/specs/2026-12-05-prog-trust-design.md` (raid-bot).

## Global Constraints

- Never change the prog a player selected (`players.prog_index`, exported `prog`). Trust starts from the exported
  `prog` (after the existing report demotion).
- `fingerprint()` on both sides stays byte-identical: new data lives only in `players[].scores`.
- Schema changes only in a new `dashboard/server/app/migrations/0019_prog_trust.sql`, additive; bump
  `REQUIRED_SCHEMA_VERSION` in `bot/db.py` to 19 in the same task. All SQL lives in `bot/db.py`, `?` placeholders,
  timestamps UTC ISO-8601 TEXT.
- Export stays clock-free for snapshotted days: everything time-based uses the day's `snapshot_utc` (`as_of`).
- Don't modify `bot/prog_scorer.py`, `bot/progpoints.py`, `bot/fflogs_api.py`.
- Config defaults (in `bot/config.py` `DEFAULTS`): `trust_band_low` 0.4, `trust_band_high` 0.7, `trust_prior_weight` 3,
  `trust_momentum_days` 30, `trust_confirm_days` 30, `rust_days` [30, 90, 180], `rust_inactive_days` 14,
  `rust_cap_experienced` [10, 1] (10+ kills → cap 1), `rust_cap_some` 2 (1–9 kills). Solver `pass2.weights.unready` 4.
- Roadblock = a prog point whose `tags` contain `"cleanup"`.
- Absent `ready_prog`/`max_prog` in the solver → exactly today's behaviour.

## Review Focus

- A player whose prog point file is missing for the fight: export must still work (no trust fields, no crash).
- A helper: trust never lowers them (ready = max = claim); the solver keeps "helpers at or below max".
- A player in the fight's last phase with a "far"-sized claim cannot exist (no next phase); `gap_kind` must not
  index past the last phase.
- Rust on a player with no dates at all (scanned before this change): no rust, not "infinitely stale".
- Draft flags: `placed_down` is computed the same way in `extract` and `check_draft` (below ready), or every
  trust-lowered player fails `check_draft`.

---

### Task 1: Schema, dates and overrides in the database

**Files:**
- Create: `dashboard/server/app/migrations/0019_prog_trust.sql`
- Modify: `bot/db.py` (`REQUIRED_SCHEMA_VERSION = 19`, `upsert_progress`, new methods)
- Test: `tests/test_prog_map_db.py`, `tests/test_trust_db.py` (new)

**Interfaces:**
- Produces:
  - columns `character_progress.last_played_utc TEXT`, `character_progress.last_kill_utc TEXT`
  - table `trust_overrides (discord_id TEXT, fight_id INTEGER REFERENCES fights(id) ON DELETE CASCADE, level TEXT CHECK (level IN ('high','low')), set_by TEXT NOT NULL, set_utc TEXT NOT NULL, PRIMARY KEY (discord_id, fight_id))`
  - `DB.upsert_progress(...)` accepts `last_played_utc` / `last_kill_utc` in the row; each only moves forward (`GREATEST`, NULL keeps the old value)
  - `DB.set_trust_override(discord_id, fight_id, level, set_by, now)`, `DB.clear_trust_override(discord_id, fight_id) -> bool`, `DB.trust_overrides(ids) -> {(did, fight_id): level}`
  - `DB.fight_dates(lodestone_ids, fight_id) -> {lodestone: {"last_played_utc", "last_kill_utc", "newest_report_start"}}` (joins `character_scans`)
  - `DB.last_party_end(ids, fight_id, before_iso) -> {did: ended_utc}` (newest ended party of a run of that fight)
  - `DB.trust_inputs(ids, before_iso) -> {"claims": [...], "parties": [...], "holdbacks": [...]}`, every fight at once:
    - claims: one row per (run, player): `run_id, fight_id, discord_id, prog_index` (the run's latest snapshot day), `taken_utc`, `character_id`
    - parties: ended parties (`ended_utc < before`) with `party_fflogs.reached_idx`: `run_id, fight_id, discord_id, target_idx, reached_idx, ended_utc, day`
    - holdbacks: not dismissed, `created_utc < before`: `run_id, fight_id, target_id, reason`

- [ ] **Step 1: Write the failing tests**

```python
def test_progress_dates_only_move_forward(ctx):
    db = ctx.db
    db.upsert_progress("L1", FIGHT, row(last_played_utc="2026-11-01T00:00:00+00:00", last_kill_utc=None), NOW)
    db.upsert_progress("L1", FIGHT, row(last_played_utc="2026-10-01T00:00:00+00:00",
                                        last_kill_utc="2026-09-01T00:00:00+00:00"), NOW)
    r = db.progress_of("L1")[FIGHT]
    assert (r["last_played_utc"], r["last_kill_utc"]) == ("2026-11-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00")

def test_trust_override_set_clear(ctx):
    ctx.db.set_trust_override("7", FIGHT, "low", "500", NOW)
    assert ctx.db.trust_overrides(["7", "8"]) == {("7", FIGHT): "low"}
    assert ctx.db.clear_trust_override("7", FIGHT) and ctx.db.trust_overrides(["7"]) == {}
```

  `tests/test_trust_db.py`: build one run with a snapshot day (use `make_run`, `fill_one_party`, `take_snapshot`),
  an ended party with `set_party_fflogs(..., reached_idx=3, ...)`, and one dismissed plus one live holdback; assert
  `trust_inputs` returns one claim row per (run, player), the party row with `reached_idx == 3`, only the live
  holdback, and `last_party_end` the party's `ended_utc`.
  Also update `row()` in `tests/test_prog_map_db.py` to include both new keys as `None`.

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_prog_map_db.py tests/test_trust_db.py -q`
Expected: FAIL (column / method does not exist)

- [ ] **Step 3: Write migration 0019 and the DB methods; bump `REQUIRED_SCHEMA_VERSION` to 19**

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_prog_map_db.py tests/test_trust_db.py tests/test_db.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dashboard/server/app/migrations/0019_prog_trust.sql bot/db.py tests/test_prog_map_db.py tests/test_trust_db.py
git commit -m "Prog trust: last played / last kill dates and trust overrides in the database"
```

### Task 2: The scan stores clear dates, last played and the newest report

**Files:**
- Modify: `bot/prog_map.py` (`scan_character`)
- Test: `tests/test_prog_map.py`

**Interfaces:**
- Consumes: Task 1 `upsert_progress` date fields.
- Produces: after a scan, `character_progress.last_kill_utc` = newest `ranks[].startTime` (epoch ms → ISO) over the
  fight's final encounters; `last_played_utc` = start of the newest listed report that has a pull matching the
  fight (report start + fight `startTime`); `character_scans.newest_report_start` set even when every fight is
  cleared (list one page: `_list` with a page cap of 1 in that case).

- [ ] **Step 1: Write the failing tests**

```python
def test_kill_dates_come_from_the_rankings(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(kills={1062: {"totalKills": 2, "ranks": [{"startTime": 1_700_000_000_000},
                                                                  {"startTime": 1_760_000_000_000}]}})
    scan(ctx, logs)
    assert ctx.db.progress_of("LANN")[t["TEA"].fight_id]["last_kill_utc"].startswith("2025-10-09")

def test_cleared_everywhere_still_learns_the_newest_report(ctx, tmp_path):
    use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(kills={1062: {"totalKills": 1, "ranks": []}}, reports=[("R9", 5000, 77)])
    res = scan(ctx, logs)
    assert ctx.db.character_scan("LANN")["newest_report_start"] == 5000
    assert len(logs.asked("recentReports")) == 1 and not logs.asked("fights(")

def test_last_played_is_the_newest_report_with_a_pull_of_the_fight(ctx, tmp_path):
    t = use_files(ctx, tmp_path, "TEA")
    logs = ScriptedLogs(reports=[("R1", 3000, 59), ("R2", 2000, 59)],
                        fights={"R1": [fpull(1, 1075, 1, 80.0)], "R2": [fpull(2, 1075, 2, 50.0)]},
                        actors={"R1": ANN, "R2": ANN})
    scan(ctx, logs)
    row = ctx.db.progress_of("LANN")[t["TEA"].fight_id]
    assert row["best_report"] == "R2" and row["last_played_utc"] == iso_ms(3000)
```

  (`iso_ms` = the same epoch-ms → ISO conversion the scan uses; import it from `bot.prog_map` if you add it there.)
  Update `test_cleared_everywhere_reads_no_reports` to the new rule: one `recentReports` request, no `fights(` reads.

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_prog_map.py -q`
Expected: the three new tests FAIL, the rest PASS

- [ ] **Step 3: Implement in `scan_character`** (keep cost: rankings dates are in the existing query; the extra
  listing only happens when nothing is uncleared and is one page)

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_prog_map.py tests/test_prog_queue.py tests/test_apicost.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bot/prog_map.py tests/test_prog_map.py
git commit -m "Prog map: store clear dates, the last pull of each fight and the newest report"
```

### Task 3: Placement rules (pure functions)

**Files:**
- Create: `bot/trust.py`
- Modify: `bot/config.py` (DEFAULTS from Global Constraints)
- Test: `tests/test_trust.py` (new)

**Interfaces:**
- Produces (all pure; `cps` = the prog point doc's `points`, each with `idx`, `phase`, `tags`):
  - `gap_kind(cps, shown: int, claim: int) -> str` in `"none" | "small" | "stretch" | "far"`
  - `band_of(value: float, cfg) -> str` in `"low" | "medium" | "high"`
  - `@dataclass(frozen=True) Evidence(shown: int | None, last_played: datetime | None, last_active: datetime | None, kills: int)`
  - `rust_steps(ev: Evidence, at: datetime, cfg) -> int`
  - `@dataclass(frozen=True) Placement(ready: int, max: int, why: str)`
  - `place(cps, claim: int, ev: Evidence, band: str, at: datetime, cfg, helper: bool = False) -> Placement`

Rules exactly as the spec's "Terms", "Placement" and "Rust" sections. Phases are ordered by first appearance in
`cps`. "Next checkpoint" is `claim == shown + 1` in idx order. Momentum: `last_played` older than
`trust_momentum_days` (or `None` with a known `shown`) lowers the band one step before the table. Rust: staleness from
`last_played` (unknown → 0), +1 if `last_active` older than `rust_inactive_days` (unknown → 0), capped by kills, then
`s_rust = max(first idx, shown - steps)`. `why` is empty when `ready == max == claim`, else one short phrase such as
`"stretch past Nails, medium trust"` or `"rust: 120 days away"`.

- [ ] **Step 1: Write the failing tests** (UWU-like cps: Garuda 0–3, Ifrit 4–7 with 5 = Nails `cleanup`, Titan 8–12)

```python
def test_gap_kinds():
    assert gap_kind(CPS, 6, 6) == "none" and gap_kind(CPS, 6, 4) == "none"
    assert gap_kind(CPS, 6, 7) == "small"
    assert gap_kind(CPS, 7, 8) == "small"                       # enrage -> next phase fresh
    assert gap_kind(CPS, 5, 6) == "stretch"                     # crosses Nails (shown at it)
    assert gap_kind(CPS, 4, 6) == "stretch"
    assert gap_kind(CPS, 2, 8) == "far" and gap_kind(CPS, 1, 12) == "far"

@pytest.mark.parametrize("band,claim,ready,mx", [
    ("low", 7, 6, 6), ("medium", 7, 7, 7), ("high", 7, 7, 7),          # small gap from 6
    ("low", 8, 5, 5), ("medium", 8, 5, 5), ("high", 8, 5, 8),          # stretch from Nails (5) to Titan fresh
])
def test_the_table(band, claim, ready, mx):
    shown = 6 if claim == 7 else 5
    p = place(CPS, claim, Evidence(shown, AT - timedelta(days=3), AT - timedelta(days=1), 0), band, AT, CFG)
    assert (p.ready, p.max) == (ready, mx)

def test_high_trust_far_goes_to_the_phase_after_what_they_showed():
    p = place(CPS, 12, Evidence(1, AT - timedelta(days=3), AT, 0), "high", AT, CFG)
    assert (p.ready, p.max) == (4, 7)

def test_unknown_shown_keeps_the_claim():
    p = place(CPS, 9, Evidence(None, None, None, 0), "low", AT, CFG)
    assert (p.ready, p.max) == (9, 9)

def test_momentum_lowers_the_band():                       # 25 days: no rust yet (under 30), momentum at 20
    p = place(CPS, 7, Evidence(6, AT - timedelta(days=25), AT, 0), "medium", AT, {**CFG, "trust_momentum_days": 20})
    assert (p.ready, p.max) == (6, 6)

@pytest.mark.parametrize("days,inactive,kills,steps", [
    (10, 1, 0, 0), (40, 1, 0, 1), (100, 1, 0, 2), (200, 1, 0, 3), (10, 20, 0, 1),
    (400, 400, 30, 1), (400, 1, 5, 2), (None, None, 0, 0)])
def test_rust_steps(days, inactive, kills, steps):
    ago = lambda d: None if d is None else AT - timedelta(days=d)
    assert rust_steps(Evidence(9, ago(days), ago(inactive), kills), AT, CFG) == steps

def test_rust_beats_trust_but_high_trust_may_try_at_what_they_reached():
    ev = Evidence(12, AT - timedelta(days=400), AT - timedelta(days=400), 30)      # 30 clears, a year away
    med, high = place(CPS, 12, ev, "medium", AT, CFG), place(CPS, 12, ev, "high", AT, CFG)
    assert (med.ready, med.max) == (11, 11) and (high.ready, high.max) == (11, 12)

def test_helpers_keep_their_claim():
    p = place(CPS, 9, Evidence(2, None, None, 0), "low", AT, CFG, helper=True)
    assert (p.ready, p.max) == (9, 9)
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_trust.py -q`
Expected: FAIL (module `bot.trust` not found)

- [ ] **Step 3: Implement the functions and config defaults**

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_trust.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bot/trust.py bot/config.py tests/test_trust.py
git commit -m "Prog trust: placement from gap, roadblocks, momentum and rust"
```

### Task 4: Trust score from events

**Files:**
- Modify: `bot/trust.py`
- Test: `tests/test_trust_score.py` (new)

**Interfaces:**
- Consumes: Task 1 `trust_inputs`, `trust_overrides`, `progscore.get_scores`, `DB.fight_dates`.
- Produces:
  - `@dataclass(frozen=True) Trust(value: float, band: str, events: int, override: str | None)`
  - `events_of(ctx, ids, at) -> {(did, fight_id): [float]}` (values 1, 0.5 or 0)
  - `trust_of(ctx, ids, fight_id, at) -> {did: Trust}`

Events per the spec's "Trust" section, at most one per (run, player, kind): backed claim (1), unbacked claim (0),
party held up (1), held the party back (0, or 0.5 when the run's only reasons are `needed_helpers`). "Backed" uses
the snapshot character's `prog_scores` (`confirmed_idx`, `confirmed_utc`) with `trust_confirm_days`. Prior: mean over
the player's other fights of `(0.5*k + sum)/(k + n)`, else 0.5. Override replaces the band only.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_new_player_is_medium(ctx, ...):          # no events
    assert trust_of(ctx, ["7"], FIGHT, AT)["7"] == Trust(0.5, "medium", 0, None)

def test_two_backed_claims_make_a_new_player_high(ctx, ...):
    # two earlier runs of FIGHT with snapshot claims at or below confirmed_idx
    t = trust_of(ctx, ["7"], FIGHT, AT)["7"]
    assert t.events == 2 and t.band == "high" and t.value == pytest.approx(0.7)

def test_trusted_elsewhere_drops_to_medium_after_one_report(ctx, ...):
    # fight A: 9 backed claims (T_A = (1.5+9)/12 = 0.875); fight B: one not_ready report
    assert trust_of(ctx, ["7"], FIGHT_B, AT)["7"].value == pytest.approx((0.875 * 3 + 0) / 4)

def test_a_party_that_reached_its_target_counts_for_a_player_without_logs(ctx, ...):
    assert trust_of(ctx, ["7"], FIGHT, AT)["7"].events == 1

def test_a_party_that_fell_short_counts_nothing_without_a_report(ctx, ...):
    assert trust_of(ctx, ["7"], FIGHT, AT)["7"].events == 0

def test_unbacked_needs_thirty_days_and_play_since(ctx, ...):
    ...

def test_dismissed_reports_and_needed_helpers(ctx, ...):
    ...

def test_override_replaces_the_band(ctx, ...):
    ctx.db.set_trust_override("7", FIGHT, "low", "500", NOW)
    assert trust_of(ctx, ["7"], FIGHT, AT)["7"].band == "low"
```

  Fill the `...` with the data setup through the DB methods (snapshots, `set_party_fflogs`, holdback inserts,
  `progscore` score rows); assert exactly the values shown.

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_trust_score.py -q`
Expected: FAIL (`trust_of` not defined)

- [ ] **Step 3: Implement `events_of` and `trust_of`** (one `trust_inputs` call for all ids; no per-player loops of
  queries)

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_trust.py tests/test_trust_score.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add bot/trust.py tests/test_trust_score.py
git commit -m "Prog trust: per-fight trust from backed claims, party checks and reports"
```

### Task 5: Export ready/max and tell the organizer

**Files:**
- Modify: `bot/trust.py` (`placements`), `bot/solver_io.py` (`build_signups`, `NOTE_PREFIXES`),
  `bot/handlers.py` (`draft_export` reply)
- Test: `tests/test_solver_io.py`

**Interfaces:**
- Consumes: Tasks 3–4.
- Produces:
  - `placements(ctx_or_db, cfg, run, claims: {did: int}, chars: {did: row | None}, helpers: set, at) -> {did: Placement}`
    (loads the doc once with `progscore.load_doc`; `{}` when the fight has no prog point file)
  - export `players[].scores` gains `"ready_prog"` and `"max_prog"` when placements exist
  - a warning starting with `TRUST_NOTE = "Trust:"` per player whose ready or max is below the claim
    (`"Trust: Name: claims P3 Fresh, seated at P2 Nails (up to P3 Fresh): stretch past Nails, medium trust"`);
    `"Trust:"` added to `NOTE_PREFIXES`
  - `draft_export` sends notes beyond the 1990-character message as follow-ups (reuse `_chunks`)

`build_signups` already has `db`, not a `Ctx`: make `trust_of`/`placements` take `(db, cfg)` or a minimal object;
pick one and use it in Task 4's tests too (ledger the ruling).

- [ ] **Step 1: Write the failing tests**

```python
def test_export_carries_ready_and_max(ctx, world):
    data, _ = solver_io.build_signups(ctx.db, run, ctx.cfg, DAY, NOW)
    assert all({"ready_prog", "max_prog"} <= set(p["scores"]) for p in data["players"])

def test_a_lowered_player_is_listed_and_the_fingerprint_does_not_move(ctx, world):
    before = solver_io.fingerprint(solver_io.build_signups(ctx.db, run, ctx.cfg, DAY, NOW)[0])
    # give player 0 a low-trust stretch: confirmed_idx well below their claim, one not_ready report
    data, warnings = solver_io.build_signups(ctx.db, run, ctx.cfg, DAY, NOW)
    p0 = next(p for p in data["players"] if p["id"] == ids[0])
    assert p0["scores"]["max_prog"] < p0["prog"]
    assert any(w.startswith("Trust:") for w in warnings) and solver_io.fingerprint(data) == before
```

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_solver_io.py -q -rs`
Expected: the two new tests FAIL

- [ ] **Step 3: Implement** (`as_of` is the snapshot time already computed in `build_signups`)

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_solver_io.py tests/test_seed.py -q -rs`
Expected: PASS, none skipped

- [ ] **Step 5: Commit**

```bash
git add bot/trust.py bot/solver_io.py bot/handlers.py tests/test_solver_io.py
git commit -m "Export: trust-based ready and max prog for the solver; the reply lists who trust lowered"
```

### Task 6: `/trust` for organizers

**Files:**
- Modify: `bot/handlers.py` (or new `bot/trust_handlers.py`), `bot/commands.py`
- Test: `tests/test_trust_command.py` (new)

**Interfaces:**
- Consumes: Task 4 `trust_of`, Task 1 override methods.
- Produces: `async def trust_command(ctx, interaction, player: discord.Member, content: str | None, level: str | None)`
  - no `level`: shows per fight (or the one `content`): value, band, events, override
  - `level` in `high` / `low` / `auto`: sets or clears the override, answers what changed
  - organizers only (`require_organizer`), ephemeral; registered as `/trust` with choices for `level`

- [ ] **Step 1: Write the failing tests** (FakeInteraction; a non-organizer is refused; `level:"low"` stores the
  override and the reply says so; `level:"auto"` clears it; show lists `medium` for a new player)

- [ ] **Step 2: Run to verify they fail**

Run: `uv run pytest tests/test_trust_command.py -q`
Expected: FAIL

- [ ] **Step 3: Implement and register**

- [ ] **Step 4: Run to verify they pass**

Run: `uv run pytest tests/test_trust_command.py tests/test_days.py -q`
Expected: PASS (`test_days` checks every command's Discord limits)

- [ ] **Step 5: Commit**

```bash
git add bot/handlers.py bot/commands.py tests/test_trust_command.py
git commit -m "/trust: organizers see and override a player's trust per fight"
```

### Task 7 (raid-solver, branch `prog-trust`): use ready and max

**Files:**
- Modify: `solve.py` (`compatible_targets`, new `ready_max`, `supporters`, `_drops`, pass-2 spread and `unready`,
  `extract` flags, stats), `check_draft.py`, `config.json`, `gen_fake.py`, `README.md`, `CONFIG.md`

**Interfaces:**
- Produces: `ready_max(p) -> (r, m)` with `m = min(scores.max_prog, prog)` and `r = min(scores.ready_prog, m)`,
  both defaulting to `prog`.
  - targets: helpers `k <= m`; others `r <= k <= m`, plus the phase bump `m + 1` only when `m == prog`, plus opt-in
    drops `k < r` with `dist(r, k) <= min(max_drop, max_drop_distance)`
  - drop = `k < r` (caps, cost, `placed_down` flag in `extract` and `check_draft`); bump = `k > prog` (unchanged)
  - spread measured from `r`; `unready` (default 4) per distance unit for `r < k <= m`
  - `supporters` compares `r` values
  - stats/report gain `seated_above_ready`

Ruling already taken (spec says drops "measured from m"): drops are measured from `r`, because seats between `r`
and `m` must not count against the drop cap. Equal when `r == m`.

- [ ] **Step 1: Baseline**

Run: `uv run python gen_fake.py --players 60 --days 5 --seed 1 -o signups60.json && uv run python solve.py signups60.json -o draft_before.json && uv run python check_draft.py signups60.json draft_before.json`
Expected: `OK: all hard rules hold`; keep the printed stats

- [ ] **Step 2: Make `gen_fake.py` give ~20% of non-helpers `ready_prog`/`max_prog` below their prog** (mix of
  `ready == max` and `ready < max`), seeded; regenerate and check `check_draft` on the OLD solver now FAILS for a
  seat above max (proves the check is live once Step 3 adds it) — if it does not fail, add the max check to
  `check_draft.py` first and see it fail

- [ ] **Step 3: Implement in `solve.py` and `check_draft.py`; add `"unready": 4` to `config.json` `pass2.weights`**

- [ ] **Step 4: Verify**

Run: `uv run python solve.py signups60.json -o draft.json && uv run python check_draft.py signups60.json draft.json`
Expected: `OK: all hard rules hold`; stats show 0 seats above max; with the trust fields removed from the signups the
draft's stats equal Step 1's baseline

- [ ] **Step 5: Docs and commit** (README: the two `scores` fields; CONFIG.md: `unready` and its place in the
  priority order, between `drop` and `bump_up`)

```bash
git add solve.py check_draft.py config.json gen_fake.py README.md CONFIG.md
git commit -m "feat: ready_prog / max_prog from the bot's trust: hard max, unready cost above ready"
```

### Task 8: Cross-repo check and bot docs

**Files:**
- Modify: `docs/feedback-and-scoring.md`, `docs/running-events.md`, `README.md` (settings table), `CLAUDE.md`
  (solver contract: the two `scores` fields), `../CLAUDE.md` is outside both repos: leave it
- Test: `tests/test_solver_io.py`

- [ ] **Step 1: Write `test_end_to_end_with_trust_and_the_real_solver`**

```python
def test_end_to_end_with_trust_and_the_real_solver(ctx, world, tmp_path):
    # as test_end_to_end_with_the_real_solver, with one player lowered by trust (max_prog < prog):
    # solve.py's draft imports, and that player's party target_idx <= their max_prog
```

- [ ] **Step 2: Run the real-solver tests**

Run: `uv run pytest tests/test_solver_io.py -rs -q`
Expected: all PASS, none skipped (including `test_end_to_end_with_trust_and_the_real_solver`)

- [ ] **Step 3: Write the docs** (trust, rust, placement, `/trust`, export reply notes, config keys)

- [ ] **Step 4: Full suite**

Run: `uv run pytest -q -rs > $CLAUDE_JOB_DIR/tmp/suite.log 2>&1; tail -1 $CLAUDE_JOB_DIR/tmp/suite.log`
Expected: `N passed`, 0 failed, 0 skipped

- [ ] **Step 5: Commit**

```bash
git add docs README.md CLAUDE.md tests/test_solver_io.py
git commit -m "Docs: prog trust, rust and /trust"
```
