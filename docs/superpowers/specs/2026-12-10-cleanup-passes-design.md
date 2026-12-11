# Cleanup passes: proving a cleanup mechanic before being seated past it

Stacks on trust seating v2 (`2026-12-10-trust-seating-v2-design.md`, PR #37). Merge #37 first.

## Intent

A point tagged `cleanup` in `prog_points/<SHORT>.json` is a mechanic people have to clear reliably (DSR Sanctity,
TOP Party Synergy, UWU Gaols, …). Today nothing checks that properly:

- Seating (trust v2) charges a step for a cleanup only when it lies **above** the player's logs. One lucky pull past
  Sanctity puts the logs past it, and the player is then seated beyond it for free.
- The scoring check (`prog_mode = "consistent"`, `progscore.cleanup_report`) is off in production and measures the
  wrong thing: the live prog map stores one best pull per scan with every earlier point marked reached, so "3 of the
  last 5 pulls" really means "3 of the last 5 best pulls"; and pulls that wiped before the mechanic count as failures.

"Reliably" means **got past it N times** (N = 3 by default), in any number of nights, counted over the player's whole
FFLogs history. Lenient on purpose: failures are not counted, passes never expire.

## Goals

- Per character, per fight, per cleanup point: how many pulls the character was in got past it (capped at N).
- Seating: a player whose logs are past a cleanup they have not passed N times is seated as still progging it.
- Cheap on FFLogs points: reuse what the scan already reads; score pulls only where the summary cannot tell.

## Non-goals

- Personal survival. "Got past" is party-level: a player who died to the mechanic and was carried through counts.
  Death data costs more API; possible later.
- Rust. Old passes never expire and do not count less. Rust already moves the logs back (`trust.rust_steps`); a
  rusty player is seated before the cleanup anyway, and discounting passes too would charge time away twice.
- Changing what players see as their prog (`/prog`, the FFLogs prog shown anywhere, `verified_prog`). Only seating
  changes.

## Anti-goals

- Charging FFLogs points per pull on every recheck.
- Treating "not counted yet" as "failed": deploying this must not suddenly cap everyone.

## Approaches considered

- **A. Trust only (picked).** The scan stores pass counts; `trust.place` caps the logs at the first unproven cleanup
  and stops charging a step for proven ones. Displays unchanged.
- **B. Cap the prog itself.** The prog map's checkpoint stops at the first unproven cleanup everywhere. Simpler to
  reason about, but a player who reached Meteors would see Sanctity as their prog.
- Counting distinct reports (nights) instead of pulls: nearly free, but stricter than intended. Rejected by Emi.

## Design

### What counts as a pass

A pull passes cleanup point `c` when it provably reached the checkpoint after `c` in the file (any later checkpoint,
a later phase, or a kill). Only pulls the character was in count (the report's actor ids against the pull's
`friendlyPlayers`, as `_best_pull` does, with the same per-scan cache). For a split fight, a kill of an earlier part
passes every cleanup of that part.

### Counting during the scan (`bot/prog_map.py`)

The scan already reads every pull's summary (`_read_pulls`) for the fights the character has not cleared. For each
uncleared target with cleanup points, after the best pull is found:

1. Free passes: `summary_checkpoint(t, f)` per pull. A pull whose summary checkpoint is past `c` passes `c`.
2. Scored passes: for a cleanup still below N, the pulls that ended in `c`'s own phase and are not already known to
   pass are scored with the full scorer (`_full_checkpoint`), furthest first (`rank_key`), until N passes are
   reached, the first pull that does not pass, or `cleanup_score_cap` scored pulls for this fight in this scan (default 10). A cleanup whose next point starts a new
   phase is never scored: the summary already shows whether a pull reached it.
3. Every counted pass is stored as its pull (report code, fight id), so re-reading a report never counts twice.

Cleared fights need nothing: a clear passed everything.

### Proven without counting

Two shortcuts, from Emi's experience of who turns out fine, so the scan spends nothing on these:

- **A clear** proves every cleanup of the fight (about 90% of cleared players are fine on them).
- **Distance:** a cleanup `c` is proven when the logs are at least `cleanup_proven_distance` checkpoints past it
  (default 3; about 70% of those players are fine). The 30% who are not show up in trust's track record (held-back
  reports, claims that did not hold) as for any other misjudged seat.

Counting (and scoring) only runs for cleanups that are passed but not proven by either rule.

### Storage (migration `0027_cleanup_passes.sql`, `REQUIRED_SCHEMA_VERSION = 27`)

- `cleanup_passes (lodestone_id TEXT, fight_id INTEGER, checkpoint_idx INTEGER, report_code TEXT, fight_no INTEGER,
  PRIMARY KEY (all five))`. The count is the number of rows; at most N are stored per cleanup.
- `character_progress.passes_hash TEXT`: the prog point fingerprint the passes were counted with. NULL = never counted.

When a full read runs with a different fingerprint than `passes_hash` (the prog point file changed), the fight's
passes are deleted and counted again from that read; then `passes_hash` is set. An incremental read adds passes and
leaves the hash.

### Seating (`bot/trust.py`)

`Evidence` gains `passes: dict[int, int] | None` (cleanup idx → passes; None = not counted).
`placements` reads it with one query for all exported players.

In `place`, for low and medium (effective band, after momentum):

- **Cap:** the logs (after rust) become `min(logs, c)` for the first cleanup `c < logs` that is not proven: fewer
  than `cleanup_passes_needed` passes (default 3), and the FFLogs logs (before rust) are less than
  `cleanup_proven_distance` checkpoints past it. They are seated as progging `c`.
- **Steps:** a cleanup between the logs and the seat costs its extra step only when it is unproven. Proven cleanups
  cost nothing extra.

High trust ignores cleanups as it does in v2: no cap, no steps. Passes are still counted for high-trust players.

When passes is None (not counted yet, no FFLogs character, logs that come only from bot parties), seating is exactly
v2.

`why` names the cleanup: `"Sanctity passed 1/3, medium trust"`.

### Removed

`prog_mode`, `progscore.MODES`, `cleanup_report`, `failed_cleanup_points`, `effective_highest`'s consistent branch,
`progpoints`' tag-consistency report, and the `/debug score` mode choice. `/debug score` shows the pass counts
instead.

### Config

`cleanup_passes_needed: 3`, `cleanup_proven_distance: 3`, `cleanup_score_cap: 10` in `bot/config.py` and `config.json`.

### Rollout

Existing rows have `passes_hash` NULL, so nobody is capped until their next full read counts them. Signup rechecks
are full reads (only the now-disabled `refresh` job is incremental), so a player's next signup counts them. No mass
rescan.

### Known limits

- A scan lists at most 500 reports. Passes older than that cannot be counted. A veteran whose only passes are that old
  is capped until they pass it again. This is rare: anyone that far past a cleanup has usually cleared the fight, and a
  clear needs no count.
- An organizer's hand-given log (a report-only scan) adds the passes in that report, like an incremental read.

## Left to the builder

- Query shapes, and where the counting helper lives (`prog_map` or a small new module).
- The exact `/debug score` layout for pass counts.
- Tests: a cleanup 3 checkpoints below the logs is proven with 0 passes and is not scored; a pull past a later phase counts free; same-phase scoring stops at N, at the first non-pass, and at the cap;
  re-reading a report does not double count; a file change resets the counts; `place` caps at an unproven cleanup for
  low and medium and not for high; proven cleanups cost no step; None behaves as v2.
