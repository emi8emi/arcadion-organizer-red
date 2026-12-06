# Prog trust: seat players where they are ready, not only where they claim

Status: approved by Emi 2026-12-06. Spans `raid-bot` (computes trust and placement) and `raid-solver`
(uses it). Related: `2026-12-05-fflogs-prog-map-design.md` (where the FFLogs progress comes from).

## Why

Some players select a prog point above what they have actually reached. Some of them are ready for it and the party
goes fine; others are not and drag the party down. Today the solver seats everyone at their selected prog (plus
the one phase bump), and FFLogs progress (`scores.verified_prog`) is exported but ignored.

We want a **trust factor per player and fight** for the claimed prog point. A trusted claim is seated as selected;
an untrusted one is steered towards what the player has shown. Players who are not ready then fill seats at their
real level, which should improve party balance as a side effect.

## Goals, non-goals, anti-goals

- **Goal:** each exported player carries a **ready prog** (where they belong) and a **max prog** (the furthest they
  may be seated). The solver never seats above max, and charges a cost for every checkpoint above ready.
- **Goal:** rust. Time away from the fight, or from playing at all, lowers where a player is seated, softened by
  experience (clears).
- **Non-goal:** changing the prog a player selected. It stays theirs; ready/max are separate numbers. The existing
  report-based demotion stays as it is and runs first (trust starts from the post-demotion prog).
- **Non-goal (for now, good next goal):** showing trust in the run hub or slot editor; time decay of old trust events; counting
  pulls played before a clear (FFLogs has no total; kills are the experience measure).
- **Anti-goal:** punishing honest players, or players who are about to reach their claim. Selecting one step above
  your logs is normal; a new player starts in the middle, not at the bottom.
- **Anti-goal:** draft churn. Trust and rust must not change the draft fingerprint.

## Approaches considered

- **A. The bot computes ready/max; the solver gets two numbers (picked).** The judgement lives where the data is:
  prog point files (roadblock tags), FFLogs, party history, reports. The cross-repo contract grows by two fields in
  `scores`, which is already outside the fingerprint. "High trust, can try it" is expressed as max above ready.
- **B. The bot sends raw signals; the solver computes trust.** The solver has no prog point tags or party history,
  so most of it would be duplicated across repos and the JSON contract would grow a lot.
- **C. The bot lowers the exported `prog`.** Simplest, but `prog` is in the fingerprint (every trust change would
  stale drafts), it contradicts "selected prog is never changed", and it cannot express "can try".

## Terms

- **claim `c`:** the exported `prog` (selected prog, after the existing demotion).
- **shown `s`:** the furthest checkpoint FFLogs confirms for this fight: the max of the prog map's
  `character_progress.checkpoint_idx` and `prog_scores.confirmed_idx`, over the player's linked characters
  (the same value exported as `verified_prog`). Unknown when there is no character, no logs, or no scan yet.
- **roadblock:** a checkpoint tagged `cleanup` in the prog point file (a consistency check, e.g. UWU's Ifrit Nails).
  A claim **crosses** a roadblock when some roadblock `k` has `s <= k < c` (shown at or before it, claiming past it).
- **gap:** where `c` sits relative to `s`:
  - **small:** `c` is the next checkpoint after `s` (the phase bump, enrage → next phase fresh, counts as next) and
    no roadblock is crossed;
  - **stretch:** anything else up to the end of the phase after `s`'s phase, including any claim that crosses a
    roadblock;
  - **far:** beyond the end of the phase after `s`'s phase.
  `c <= s` is no gap: the claim is backed.

## Placement (the table Emi gave)

Trust bands: **low** below 0.4, **medium** 0.4 to 0.7, **high** 0.7 and up (config).

| | small gap | stretch / roadblock | far |
|---|---|---|---|
| **low** | ready = max = `s` | ready = max = `s` | ready = max = `s` |
| **medium** | ready = max = `c` | ready = max = `s` | ready = max = `s` |
| **high** | ready = max = `c` | ready = `s`, max = `c` (a try) | ready = first checkpoint of the phase after `s`; max = last checkpoint of that phase, below `c` |

- No gap: ready = max = `c`.
- Unknown `s` (no character, no logs on this fight, or not checked yet): the claim stands, ready = max = `c`
  (Emi). It gets tested when the party ends, through the party-end check (see Trust events).
- **Momentum:** if the player has not played this fight for `trust_momentum_days` (30), the gap is judged one band
  lower (high → medium, medium → low). Recent progress makes a claim above the logs believable; old progress does not.
- **Rust** is applied after the table and trust cannot override it (Emi: 30 clears and a year away still should not
  go straight into a clear party): `s_rust = s - rust_steps`, then ready = min(ready, `s_rust`) and
  max = min(max, `s_rust`), except high trust keeps max = min(max, `s`) (they may try at what they really reached,
  with the cost).

### Rust

Measured at the day's snapshot time (not the clock), so the export stays deterministic.

- **Fight staleness:** days since the player last played this fight (newest pull or kill seen in FFLogs, or an
  ended bot party of this fight, whichever is newer): under 30 → 0 steps, 30–89 → 1, 90–179 → 2, 180+ → 3.
- **Inactivity:** no report of any content for 14+ days → +1 step on every fight.
- **Experience:** 10+ kills → rust capped at 1 step ("just short of Clear"); 1–9 kills → capped at 2; uncleared
  → no cap.
- A step is one checkpoint down, never below the first checkpoint. Playing again (a newer log or an ended bot party)
  resets it naturally; nothing is stored.
- All thresholds are config keys.

## Trust

A number in 0..1 per (player, fight), from events on that fight, starting from the player's record elsewhere:

`T = (prior * k + sum(events)) / (k + n)` with `k = 3` (config), `n` the number of events on this fight.

- **prior:** the mean `T` of the player's other fights that have events, else 0.5. A player trusted elsewhere starts
  high and needs a couple of good parties to confirm; one with a poor record starts low.
  With `k = 3`: a 0.85 prior drops to 0.64 (medium) after one failure; a new player reaches 0.7 (high) after two
  confirmations.
- **Events** (each 1 = the claim held up, 0 = it did not), one per (run, player) at most per kind:
  - **backed claim, 1:** at a day's snapshot the claim was at or below what FFLogs showed then (or FFLogs confirmed
    it within 30 days after). Honest players build trust this way.
  - **unbacked claim, 0:** the claim was above FFLogs, and 30+ days later FFLogs still does not show it although the
    player has played the fight since.
  - The bot keeps only the highest confirmed checkpoint and the date of its pull, not a history. So "backed" means
    that checkpoint is at or above the claim and its pull is no later than 30 days after the snapshot; "unbacked"
    means it is still below the claim, the snapshot is 30+ days old, and `last_played_utc` is after the snapshot.
  - **party held up, 1:** an ended bot party with a party-end FFLogs check (`party_fflogs.reached_idx`, usually only one party member uploads logs, and having multiple logs wouldn't necessarily help validating) reached the party's target, while the player's claim was not backed
    by their own logs (claim above `s`, or `s` unknown). This is how players without logs earn trust.
  - A party that falls short of its target is **not** by itself a 0 for its unbacked members: one player can sink a
    party, so the failure is only pinned on someone through a report (below).
  - **held the party back, 0:** a report against the player that was not dismissed, reason `not_ready` or
    `early_wipes` (`needed_helpers` counts 0.5).
- **Organizer override:** a new `/trust` organizer command sets high / low / auto per player and fight; it replaces
  the band, not the events.
- Computed on the fly at export from existing tables (`day_snapshots`, `parties`, `party_fflogs`,
  `party_holdbacks`, `prog_scores`, `character_progress`), batched for all exported players.

## Changes

### raid-bot

- **Migration `0019_prog_trust.sql`** (additive; bump `REQUIRED_SCHEMA_VERSION` to 19):
  `character_progress.last_played_utc`, `character_progress.last_kill_utc`, and a `trust_overrides` table
  (`discord_id`, `fight_id`, `level` high/low, `set_by`, `set_utc`, primary key (discord_id, fight_id)).
- **Scan (`prog_map.py`):**
  - Clear dates: `encounterRankings` already returns each ranked kill's `startTime`; store the newest as
    `last_kill_utc`. Same query, no extra cost.
  - Last played: the newest pull of the fight among the reports already read → `last_played_utc`.
  - Inactivity: today the report list is skipped when every fight is cleared, so the newest report is unknown. List
    at least page 1 always, so `character_scans.newest_report_start` is known for everyone (~1 point).
  - `upsert_progress`: both dates only move forward.
- **New `bot/trust.py`:** `trust_of(ctx, ids, fight_id, at)` → `{did: (T, band, events)}` and
  `placement(ctx, players, fight, at)` → `{did: {"ready", "max", "why"}}`. `why` is a short reason for the organizer
  ("stretch past Nails, medium trust", "rust: 120 days away").
- **Export (`solver_io.py`):** `scores` gains `ready_prog` and `max_prog` (checkpoint idx, or absent when unknown).
  `fingerprint()` already drops `scores`: unchanged. The export reply lists every player seated below their claim,
  with the reason, so the organizer sees what trust changed.
- **`/trust` command** for organizers (set / clear / show a player's bands per fight).
- **Docs:** `docs/feedback-and-scoring.md` (trust, rust, placement), `docs/running-events.md` (export reply,
  `/trust`), README settings table (new config keys).

### raid-solver

- **`compatible_targets`:** with `max_prog = m` and `ready_prog = r` present, a non-helper's targets are those of
  the current rule computed from `m` (exactly `m`, drops opt-in measured from `m`), plus every checkpoint from `r` to
  `m` without needing drop opt-in. The phase bump only applies when `m` equals the claim. Helpers: at or below `m`.
  Absent fields → today's behaviour.
- **Support (`supporters`):** compares ready progs, not claims.
- **Pass 2:** new weight `unready` (default 4, same as `drop`): cost per distance unit a seat's target is above the
  player's ready prog. Pass 1 is unchanged, so a "try" is used only when it adds a full party.
- **`check_draft.py`:** re-checks max via the shared `compatible_targets` (hard rule on both sides).
- **`gen_fake.py`:** some players get `ready_prog`/`max_prog` below their claim.
- **Docs:** README (the two `scores` fields), CONFIG.md (`unready` weight and its place in the priority order).

## Verification

- raid-bot: unit tests per rule (gap categories, roadblock crossing, each table cell, momentum, rust thresholds and
  experience caps, prior and events, override), export tests (fields present, fingerprint unchanged when trust
  changes), and `uv run pytest tests/test_solver_io.py -rs` with the real solver (must run, not skip).
- raid-solver: `gen_fake.py` → `solve.py` → `check_draft.py` prints `OK`; compare `stats` before/after: no player
  seated above max, fewer seats above ready than before.

## Calls made in this design (Emi to check)

- Band edges 0.4 / 0.7, prior weight `k = 3`, momentum 30 days, rust thresholds 30/90/180 days and 14 days
  inactive, experience caps at 10 and 1 kills, `unready` weight 4.
- Gap categories (small / stretch / far) as defined above; a roadblock crossing is always at least a stretch.
- High trust + far: seated within the phase after what they have shown ("a later P2 prog party").
- Rust beats trust; high trust may still try at their real reached point.
- Trust is computed at export time (not stored), so it is always current and needs no background job.
- The import does not re-check trust caps; `check_draft.py` and the solver do.
- Override is per player and fight.
- A party falling short counts against an unbacked member only through a report, not on its own.
