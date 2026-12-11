# Prog Trust Seating v2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Seat players one checkpoint past their logs (tentatively two), with a grace period for new players and a cheaper tentative seat for high trust.

**Architecture:** `bot/trust.py:place()` gets the new table and a `grace` flag; a new `DB.grace_inputs` query feeds grace and the no-FFLogs fallback into `placements()`; the export adds `scores.unready_scale`, which `raid-solver/solve.py` multiplies into its `unready` charge.

**Tech Stack:** Python, PostgreSQL (psycopg via `bot/pg.py`), pytest; OR-Tools CP-SAT in `raid-solver`.

**Spec:** `docs/superpowers/specs/2026-12-10-trust-seating-v2-design.md` (replaces the placement table of `2026-12-05-prog-trust-design.md`).

## Global Constraints

- Never seat a non-helper above their claim; helpers keep their claim.
- `scores` stays outside the fingerprint on both sides; no schema migration.
- New config (`bot/config.py` DEFAULTS, documented in README "Settings" and `docs/feedback-and-scoring.md`): `trust_grace_parties` = 3, `trust_high_unready_scale` = 0.5.
- `unready_scale` is optional; missing means 1; the bot sends it only when it is not 1.
- Grace ends at `trust_grace_parties` finished non-helper parties on the fight, or after any finished party in which the player was reported: a not-dismissed holdback with a reason in `demote_reasons`, from at least `holdback_min_reporters` different reporters other than the player.
- Commit only when Emi asks; commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. The solver change is its own branch in `../raid-solver`.

## Review Focus

- A claim at or below L after rust: must stand (ready = max = claim), never be raised.
- L near the last checkpoint: L+1/L+2 must clip at the fight's last checkpoint and at the claim.
- A player both in grace and with no FFLogs and no parties: claim stands, no warning.
- A reported party whose reporters are the player themself plus one other: does not end grace (2 *other* reporters).
- A dismissed report: does not end grace.

---

### Task 1: The new placement table

**Files:**
- Modify: `bot/trust.py` (`Placement`, `place`)
- Test: `tests/test_trust.py` (rewrite the v1 table tests; keep `test_gap_kinds`, `test_bands`, `test_rust_steps`, helpers, backed claim)

**Interfaces:**
- Produces: `Placement(ready: int, max: int, why: str, unready_scale: float = 1.0)`;
  `place(cps, claim, ev, band, at, cfg, helper=False, grace=False) -> Placement`.
  `gap_kind`, `rust_steps`, `band_of` unchanged (gap_kind is no longer used by `place` but stays for the `why` text and the sim).

Rule (spec "The rule"): `L = max(first, ev.shown - rust_steps)`; claim ≤ L → `(claim, claim, "")`. Effective band: one lower when `away >= trust_momentum_days` (or unknown) and band ≠ low. Steps `(normal, tentative)`: low (0, 1), medium/high (1, 2). For each seat s in `L+1 .. min(claim, last)`: `k = s - L` plus, for low/medium only, the number of `cleanup` checkpoints c with `L <= c < s`; `k <= normal` → ready = max = s; `k <= tentative` → max = s. Grace → max = claim. `unready_scale = cfg["trust_high_unready_scale"]` when the effective band is high, else 1.0. `why` is empty when `(ready, max) == (claim, claim)`, else names the band (and "(not played lately)" when momentum lowered it), any cleanup passed (`"past Nails"`), rust (`"rust: N days away"` as v1) and `"grace"` when grace raised max.

- [ ] **Step 1: Write the failing tests** (CPS fixture as in the file: Nails = 5 is cleanup, phases G 0-3, I 4-7, T 8-12)

```python
@pytest.mark.parametrize("band,shown,claim,ready,mx", [
    ("low", 2, 9, 2, 3), ("medium", 2, 9, 3, 4), ("high", 2, 9, 3, 4),      # no cleanup on the way
    ("low", 6, 7, 6, 7), ("medium", 6, 7, 7, 7),                              # claim = L+1
    ("low", 5, 9, 5, 5), ("medium", 5, 9, 5, 6), ("high", 5, 9, 6, 7),      # L is Nails: low/medium pay a step
    ("low", 4, 9, 4, 5), ("medium", 4, 9, 5, 5), ("high", 4, 9, 5, 6),      # Nails is L+1: passing it to L+2 costs
    ("medium", 11, 12, 12, 12), ("high", 12, 12, 12, 12),                    # clipped at the last checkpoint / claim
])
def test_the_v2_table(band, shown, claim, ready, mx):
    p = place(CPS, claim, fresh(shown), band, AT, CFG)
    assert (p.ready, p.max) == (ready, mx)

def test_high_trust_pays_less_for_a_try():
    assert place(CPS, 9, fresh(2), "high", AT, CFG).unready_scale == 0.5
    assert place(CPS, 9, fresh(2), "medium", AT, CFG).unready_scale == 1.0

def test_grace_never_caps_the_claim_but_keeps_the_normal_seat():
    p = place(CPS, 12, fresh(1), "medium", AT, CFG, grace=True)
    assert (p.ready, p.max) == (2, 12) and "grace" in p.why

def test_momentum_lowers_the_band():   # medium judged as low after 25 days with momentum at 20
    p = place(CPS, 7, Evidence(6, AT - timedelta(days=25), AT, 0), "medium", AT, {**CFG, "trust_momentum_days": 20})
    assert (p.ready, p.max) == (6, 7)

def test_rust_lowers_the_logs_the_table_starts_from():   # away 30+ days also drops medium to low (momentum)
    ev = Evidence(12, AT - timedelta(days=400), AT - timedelta(days=400), 30)    # 30 clears: rust capped at 1, L = 11
    p = place(CPS, 12, ev, "medium", AT, CFG)
    assert (p.ready, p.max) == (11, 12)
    ev2 = Evidence(12, AT - timedelta(days=100), AT - timedelta(days=1), 0)      # rust 2: L = 10
    p = place(CPS, 12, ev2, "medium", AT, CFG)
    assert (p.ready, p.max) == (10, 11) and "rust" in p.why

def test_why_names_the_cleanup_and_the_band():
    assert place(CPS, 9, fresh(5), "medium", AT, CFG).why == "past Nails, medium trust"
```

Keep `test_rust_never_goes_below_the_first_checkpoint` with its expectation re-derived (claim 1, shown 1, rust 4 → L = 0, momentum makes medium low: ready 0, max 1). Delete `test_the_table`, `test_far_with_low_or_medium_trust_is_what_they_showed`, `test_high_trust_far_goes_to_the_phase_after_what_they_showed`, `test_rust_beats_trust_but_high_trust_may_try_at_what_they_reached`, `test_why_names_the_roadblock_and_the_band`.

- [ ] **Step 2: Run** `uv run pytest tests/test_trust.py -q -n0` — Expected: the new tests FAIL (old table values / missing `grace`, `unready_scale`).
- [ ] **Step 3: Implement** `Placement.unready_scale` and the new `place` in `bot/trust.py`; add `trust_grace_parties: 3` and `trust_high_unready_scale: 0.5` to `bot/config.py` DEFAULTS next to the other `trust_*` keys. Update the module docstring to point at the v2 spec.
- [ ] **Step 4: Run** `uv run pytest tests/test_trust.py -q -n0` — Expected: PASS.
- [ ] **Step 5: Commit** (when Emi has asked for commits): `Prog trust: seat one past the logs, tentatively two`.

### Task 2: What grace is read from

**Files:**
- Modify: `bot/db.py` (new method next to `last_party_end`)
- Test: `tests/test_trust_db.py`

**Interfaces:**
- Produces: `DB.grace_inputs(ids, fight_id, before, reasons, min_reporters) -> {discord_id: {"parties": int, "reported": bool, "reached": int | None}}` — finished (`ended_utc < before`) parties of runs of `fight_id` where the player sat as non-helper (`party_members.is_helper = 0`); `reached` = max `party_fflogs.reached_idx` over them (None if none checked); `reported` = some such party has ≥ `min_reporters` distinct `reporter_id <> target_id` holdbacks on the player with `reason = ANY(reasons)`, `dismissed_utc IS NULL`, `created_utc < before`. Players with no such party are absent. One query (or two) for all ids.

- [ ] **Step 1: Write the failing tests** using the existing `setup()` (pa: players 1-8 ended, checked reached 3; player 2 reported 1 for not_ready; 3's report dismissed):

```python
def test_grace_inputs_count_parties_reach_and_reports(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    before = iso(ctx.now()) + "z"
    got = ctx.db.grace_inputs(["1", "3", "9"], run["fight_id"], before, ["not_ready", "early_wipes"], 1)
    assert got["1"] == {"parties": 1, "reported": True, "reached": 3}
    assert got["3"]["reported"] is False                     # dismissed
    assert "9" not in got                                    # pb never ended
    two = ctx.db.grace_inputs(["1"], run["fight_id"], before, ["not_ready", "early_wipes"], 2)
    assert two["1"]["reported"] is False                     # one reporter is not enough at 2

def test_grace_inputs_skip_helper_seats_and_self_reports(ctx, make_run, clock):
    run, pa = setup(ctx, make_run, clock)
    ctx.db.conn.execute("UPDATE party_members SET is_helper = 1 WHERE party_id = ? AND discord_id = '4'", (pa,))
    ctx.db.replace_holdbacks(ctx.db.party(pa), "5", [("5", "not_ready", "")], ctx.now())
    ctx.db.conn.commit()
    got = ctx.db.grace_inputs(["4", "5"], run["fight_id"], iso(ctx.now()) + "z", ["not_ready"], 1)
    assert "4" not in got and got["5"]["reported"] is False
```

- [ ] **Step 2: Run** `uv run pytest tests/test_trust_db.py -q -n0` — Expected: FAIL, `DB` has no `grace_inputs`.
- [ ] **Step 3: Implement** `grace_inputs` in `bot/db.py` (`?` placeholders, `ANY(?)` for lists, as `trust_inputs`).
- [ ] **Step 4: Run** the same — Expected: PASS.
- [ ] **Step 5: Commit**: `Prog trust: read finished parties and reports for grace`.

### Task 3: Grace, the no-FFLogs fallback and the export

**Files:**
- Modify: `bot/trust.py` (`placements`), `bot/solver_io.py` (~line 166, export loop), `README.md` (Settings: two new keys), `docs/feedback-and-scoring.md` ("Prog trust" section: replace the table, add grace, no-FFLogs, `unready_scale`), `CLAUDE.md` (solver contract line: mention `unready_scale`), `docs/running-events.md` only if its trust sentence becomes wrong.
- Test: `tests/test_solver_io.py` (prog trust section), `tests/test_scores.py` if its expectation moves.

**Interfaces:**
- Consumes: `place(..., grace=)` and `Placement.unready_scale` (Task 1); `DB.grace_inputs` (Task 2).
- Produces: export `players[].scores.unready_scale` (float, only when ≠ 1).

In `placements()`: call `db.grace_inputs(ids, run["fight_id"], iso(at), cfg["demote_reasons"], cfg["holdback_min_reporters"])` once. Per player: `g = gi.get(did)`; `grace = not g or (g["parties"] < cfg["trust_grace_parties"] and not g["reported"])`; when `shown.get(did) is None`: if `g` and `g["reached"] is not None`, use `g["reached"]` as `Evidence.shown`, else leave None (claim stands). In `solver_io.py`, after setting ready/max: `if pl.unready_scale != 1: p["scores"]["unready_scale"] = pl.unready_scale`. The `TRUST_NOTE` warning keeps its shape (`claims X, seated at Y (up to Z): why`).

- [ ] **Step 1: Write the failing tests** in `tests/test_solver_io.py`, reusing `lowered()` and the prog_scores insert from `test_a_lowered_player_is_listed_and_the_fingerprint_does_not_move` (claim 9, FFLogs 2, medium, new player → in grace):

```python
def test_a_new_player_in_grace_may_try_the_claim(ctx, world):
    ...                                          # as the lowered test: claim 9, confirmed 2
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 9)
    assert "grace" in next(w for w in warnings if w.startswith("Trust:"))

def test_after_grace_medium_is_capped_two_past_the_logs(ctx, world, monkeypatch):
    ...                                          # same, with ctx.cfg["trust_grace_parties"] = 0
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (3, 4)

def test_high_trust_exports_a_cheaper_try(ctx, world):
    ...                                          # set_trust_override("1", 1, "high", "500", NOW)
    assert p1["scores"]["unready_scale"] == 0.5
    assert all("unready_scale" not in p["scores"] for p in data["players"] if p["id"] != "1")

def test_no_fflogs_uses_the_bot_parties_reach(ctx, world, monkeypatch):
    ...                                          # monkeypatch ctx.db.grace_inputs -> {"1": {"parties": 3, "reported": False, "reached": 1}}
    assert (p1["scores"]["ready_prog"], p1["scores"]["max_prog"]) == (2, 3)   # claim 9, L = 1, medium, out of grace
```

Re-derive the expectations of the existing trust tests that move under the new table (`test_a_lowered_player_is_listed_…`: now (3, 9) in grace and the note says grace; `test_end_to_end_with_trust_and_the_real_solver`; the `test_drop_checkpoints_count_from_the_ready_prog` cases) from the Task 1 rule, keeping what each test is about. The numbers above assume no cleanup checkpoint between 1 and 4 in the test fight; read the `prog_points` file `world` uses first and re-derive them if it has one.

- [ ] **Step 2: Run** `uv run pytest tests/test_solver_io.py tests/test_scores.py -q -n0 -rs` — Expected: new tests FAIL; check the real-solver tests ran, not skipped.
- [ ] **Step 3: Implement** `placements()` and the export line; write the docs.
- [ ] **Step 4: Run** `uv run pytest tests/test_solver_io.py tests/test_scores.py tests/test_trust*.py -q -n0 -rs` — Expected: PASS, solver tests not skipped. Then `uv run pytest -q` — Expected: all pass.
- [ ] **Step 5: Commit**: `Prog trust: grace for new players, bot parties when FFLogs has nothing, cheaper tries for high trust`.

### Task 4: Solver: per-player `unready_scale`

**Files (repo `../raid-solver`, branch `trust-unready-scale` from `main`, in a worktree; leave the untracked `draft_edited.json` alone):**
- Modify: `solve.py:377` (the `unready` term), `gen_fake.py` (`add_trust`), `README.md` ("Prog trust" section), `CONFIG.md` (`unready` row).

**Interfaces:**
- Consumes: `players[].scores.unready_scale` (Task 3).

`solve.py`: the term becomes `w["spread"] + (round(w.get("unready", 4 * WEIGHT_SCALE) * pl.get("scores", {}).get("unready_scale", 1)) if k > r else 0)` (weights are integers for CP-SAT). `gen_fake.add_trust`: of the players given a try (max = claim), half also get `"unready_scale": 0.5`, drawn from the same `rng` after the existing draws so earlier fields don't change. Docs: one sentence each — missing means 1, the bot sends 0.5 for high trust.

- [ ] **Step 1: Verify the baseline**: `uv run python gen_fake.py --players 80 --days 3 --seed 1 --trust 0.35 -o /tmp/claude-1000/s/682842131262/scratchpad/su.json` (check `gen_fake.py --help` for the exact trust flag name), solve, `check_draft.py` — Expected: `OK: all hard rules hold`.
- [ ] **Step 2: Implement** the three changes.
- [ ] **Step 3: Verify**: same generate → `solve.py` → `check_draft.py` — Expected: `OK`; `grep -c unready_scale` on the signups > 0. Then in raid-bot run `uv run pytest tests/test_solver_io.py -q -n0 -rs` against this solver checkout — Expected: PASS, not skipped.
- [ ] **Step 4: Commit** (when asked): `Per-player unready_scale from the bot's prog trust`. PR against `main`; the bot PR says "needs arcadion-solver #N" (an old solver ignores the field, so order is not critical).

### After the tasks (not code)

Rerun `/tmp/claude-1000/s/682842131262/scratchpad/compare/compare.py` against the real `trust.place` (drop the sketch) and the solver sweep, and republish the comparison artifact.
