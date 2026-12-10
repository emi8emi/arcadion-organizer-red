# Prog trust seating, v2: one above the logs, tentative seats, grace

Replaces the placement table of `2026-12-05-prog-trust-design.md` (trust events, bands, overrides, rust stay).
Comparison of the old and new rule on TOP: https://claude.ai/artifact/DJieqqe8D9VncePTiwTLXq

## Why

v1 holds a player at the checkpoint FFLogs confirms (the logs, L) unless the gap is tiny, so medium trust (every new
player) is held at L for 82 of 91 TOP claims above it, and nobody gets past their logs without an organizer moving
them. The intent was the opposite: progging means being seated one checkpoint past what you've seen. Trust exists to
stop low-trust players who "prog lie" (claim more to get better parties) from lowering the parties of players really
at that checkpoint. Separately, FFLogs can be wrong or missing for new players, and the first live test is all new
players, so trust needs a grace period before it caps anyone.

## Goals / non-goals / anti-goals

- Goal: normal progression (L+1) without organizer action for medium and high trust.
- Goal: low trust can still be seated above L, but only when the solver has nobody better.
- Goal: no player is capped below their claim while the bot has too little evidence about them (grace).
- Non-goal: high trust reaching further than L+2 (the "longer reach" of v1). **Possible improvement**, see the end.
- Anti-goal: a seat above the claim, ever. Anti-goal: drafts going stale because of trust (scores stay outside the
  fingerprint).

## The rule

L = the logs checkpoint after rust (as v1: `rust_steps` lowers it, capped by kills). C = the claim.
Everything is capped at C and the fight's last checkpoint; a claim at or below L stands.

| Band | Normal seat (ready) | Tentative up to (max) | Tentative cost |
|------|---------------------|-----------------------|----------------|
| low | L | L+1 | normal |
| medium | L+1 | L+2 | normal |
| high | L+1 | L+2 | lower (`unready_scale`) |

- **Cleanup:** for low and medium, every `cleanup`-tagged checkpoint c with L ≤ c < seat costs one step (a seat that
  would be normal becomes tentative; one that would be tentative is not allowed). High ignores cleanup.
- **Momentum** (as v1): 30+ days away from the fight (`trust_momentum_days`) judges a claim above L one band lower.
- **Helpers:** unchanged, the claim stands.
- **Overrides** (`/trust`): unchanged, they set the band.

## Grace

A player is in grace on a fight until they have finished 3 non-helper bot parties on it (`trust_grace_parties`), or
1 party in which they were reported: a holdback with a `demote_reasons` reason (not ready, early wipes) from at least
`holdback_min_reporters` (2) different other players. Reports in the first parties end grace after that party.

In grace: ready comes from the table (band as computed; a new player is medium), max = C. The claim is never capped,
the solver still prefers the normal seat.

## No FFLogs character

With finished non-helper bot parties on the fight: L = the furthest checkpoint they reached in them, then the table and
grace apply as normal. With none: the claim stands (as v1), so their first parties are not capped.

## Solver contract

- New optional `players[].scores.unready_scale` (number, default 1): the solver multiplies that player's `unready`
  charge by it. The bot exports `trust_high_unready_scale` (config, 0.5) for high trust, nothing otherwise.
- Stays outside the fingerprint; an older solver ignores it.
- Changes: `raid-solver/solve.py` (the `unready` term), `gen_fake.py` (some high-trust players get it),
  `raid-solver/README.md`; bot `solver_io.py`, `trust.py`, `config.py`/`config.json`, `docs/feedback-and-scoring.md`,
  `CLAUDE.md` solver contract line.
- Export warnings (`TRUST_NOTE`) keep their shape; the reason text says "grace" when the player is in it.

## Approaches considered

1. **Per-player cost in `scores` (chosen).** Real priority for high trust; small cross-repo change, backward
   compatible.
2. Bot only, high = medium except cleanup. Faster, but drops the asked-for priority.
3. Give high a further normal seat. That is longer reach, decided against for now.

## Decided by Emi

- The table above, high ignores cleanup, no longer reach for now.
- Soft grace, 3 parties, 1 if reported.
- Option 1 for priority.
- No FFLogs character and no finished bot parties: the claim stands.

## My calls (correct if wrong)

- "Reported" = a demote-reason holdback by ≥ 2 other reporters in one party.
- Rust and momentum stay on top of the new table.
- No FFLogs character but finished bot parties: L = the furthest checkpoint reached in them.
- High's tentative cost: 0.5 × `unready`.
- No schema change: grace is counted from existing party and holdback rows.

## Left to the builder

- How the party count and reports are read (extend `db.trust_inputs` or a new `DB` query, one query for all
  exported players).
- Test fixtures; rerun the comparison and the solver sweep after.

## Possible improvement

High trust tentative up to the end of the next phase (v1's reach), if L+2 turns out too tight in live tests.
