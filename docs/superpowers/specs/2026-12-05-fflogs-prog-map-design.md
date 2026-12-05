# FFLogs prog map: every character's furthest reach on every tracked fight

Status: draft for approval, 2026-12-05.

## Why

Organizers need to know how far each registered player has really got, from FFLogs, on every ultimate and on the
current savage tier, not only on the fight of the event at hand. The current registration lookup (`prog_lookup.py`)
reads the newest 60 reports with every pull of every fight, scores only fights that have a prog point file (just
UWU today), and only looks at one encounter id per fight. Its cost estimates were also unreliable (see Measurements).

## Goals

- For every verified character, store per tracked fight: cleared or not (lifetime), and otherwise the furthest pull
  in the character's newest 500 reports (phase, boss %, which pull). Where the fight has a prog point file, also the
  checkpoint reached.
- A player's reach is computed from the characters **currently linked** to them, so unlinking a character takes its
  progress away from the player.
- Progress is cached per character (by Lodestone id) for `prog_cache_days` after its last link is removed, so a
  re-link (by anyone) does not spend FFLogs points again.
- Stay well inside the 3,600 points/hour budget, and never starve the party-end lookups.

## Non-goals

- The solver using any of this (the export's `verified_prog` keeps its meaning; changing the solver needs Emi's go-ahead).
- Prog older than the newest 500 reports on fights the character has **not** cleared (agreed: fine to miss).
- Private logs and hidden characters (FFLogs does not show them to a client token).
- Detailed (cast-based) prog points for the other fights: the dummy files are placeholders for the editor.
- Changing the party-end lookup (`progscore.score_character` path), or the web dashboard.

## Anti-goals

- Register a character with clears, unlink it, and keep the clears. Must not happen.
- Registrations using so many points that party-end lookups wait.
- Modifying `bot/prog_scorer.py`, `bot/progpoints.py` or `bot/fflogs_api.py` (vendored; wrap them).

## Measurements (2026-12-05, exact per-request cost from `rateLimitData.currentRequest`)

| Request | Points |
|---|---|
| Character id + report total | 1 |
| `encounterRankings` for one encounter (kills, each with report code + fight id) | 1 |
| 22 `encounterRankings` aliased in one query (all ultimates, all eras, + savage tier) | 22 |
| `zoneRankings`, one zone | 5 |
| `recentReports(limit:100)` with `code startTime zone{id}` | 2 |
| `recentReports(limit:50)` with every pull | 51 (100 exceeds the 50,000 complexity limit) |
| One report's `fights` (alone, or 10 aliased = 10) | 1 each |
| One report's player list (`masterData.actors(type:"Player")`) | 1 |
| One pull's enemy casts (a full 18-minute FRU kill, one page) | 1 |
| A pull's `phaseTransitions` | 1 |

API limits found: `recentReports` takes `limit` 1–100 and `page` 1–5, so a character's newest **500** reports are
the most the character listing reaches (Senbon Zakura: 617 reports, window back to 2024-07-11).
`encounterRankings` with the default `partition: 0` returned the same kills as `-1` on the one zone checked.

Why the old numbers were off: events were counted at 4–6 points (they included enemy HP events and the full
report metadata with abilities); the hourly counter delta is wrong across an hour reset and counts other users of
the client; repeat runs on the same characters may hit FFLogs' cache; only UWU was measured.

End-to-end trial on Senbon Zakura (Behemoth): kills on 22 encounters (22 points) found UWU, TEA, DSR, TOP and the whole
savage tier; UCoB, FRU and Dancing Mad uncleared. Paging 500 reports (10 points) gave 128 reports in the uncleared
fights' zones; reading them found DM's furthest pull (P3, 63.6 %, 892 pulls) and FRU's (P1, 90 %); no UCoB pulls in
the window. The trial read player lists for every report (2 points each, 367 total); the design below reads them only
for the top pulls, about 165 for this character. Characters who cleared everything cost about 23.

## Approaches considered

1. **Kills first, then only the reports that matter (chosen).** Rankings mark cleared fights for ~1 point per
   encounter id; only uncleared fights page the cheap report list and read pulls of reports in their zones; casts are
   read for the single best pull. Lifetime for clears, 500-report window for prog. ~23 points for someone who
   cleared everything, ~165 for a heavy progger, a few points per incremental refresh.
2. Fix the current list-with-pulls approach (newest 60 reports). ~60+ points, misses older clears and every old-era
   encounter id.
3. Kills only. ~22 points, but no prog on uncleared fights until the player raids with us.

Chosen: 1 (Emi, 2026-12-05).

## Design

### Tracked fights: the prog point files

Every fight to map has a prog point file in `prog_points/` (Emi, 2026-12-05: no separate tracked list). Each file
carries an `fflogs` block next to the usual fields; the vendored loader ignores it, so the bot reads it from the raw
JSON:

```json
"encounter_id": 1074,
"fflogs": {"encounters": [{"id": 1074, "zone": 59}, {"id": 1061, "zone": 43}, {"id": 1048, "zone": 30},
                          {"id": 1042, "zone": 23}],
           "difficulty": 0}
```

`encounters` lists every expansion's version, the scored one (`encounter_id`) first; `difficulty` is 101 for savage.
A fight FFLogs splits into several encounters (M12S: Lindwurm 104, then Lindwurm II 105) is still **one file**: each
encounter carries `"part": "<point phase name>"`, in fight order. A pull is evaluated only against the points of its
own part, every point of an earlier part counts as reached (a Lindwurm II pull means the door died), and the fight
is cleared only by a kill of the last part (whose id is `encounter_id`).
Bundled (done): UWU (real points, now with all four eras), and dummy files for UCoB, TEA, DSR, TOP, FRU, Dancing
Mad (one "Fresh" point per FFLogs phase, intermissions included, phase names from FFLogs' `Report.phases`) and the
AAC Heavyweight savage fights M9S, M10S, M11S (Fresh, boss < 75 / 50 / 25 %) and M12S (the same for each of its
two parts). Every file
gets the automatic Clear. The editor can refine the dummy files later; it must keep the `fflogs` block. A new
savage tier is a new set of files. Side effect: the bot creates these fights on start, so they appear wherever a
fight is picked (`/run create`, `/debug score` now needs `content`).

### Storage (migration 0018, additive)

- `character_progress` — one row per (`lodestone_id`, `fight_id`): `kills` (lifetime, from rankings),
  `cleared` (0/1), `best_report`, `best_fight_id`, `best_encounter`, `best_phase`, `best_phase_abs`,
  `best_intermission`, `best_boss_pct`, `best_at_utc`, `checkpoint_idx`,
  `checked_utc`. Keyed by Lodestone id, **not** `characters.id`, so it survives an unlink. Only goes up: a new
  scan never lowers `cleared`, `best_*` (compared by `best_phase_abs`, then boss %) or `checkpoint_idx`.
- `character_scans` — one row per `lodestone_id`: `fflogs_id`, `scanned_utc`, `newest_report_start` (for incremental
  refreshes), `unlinked_utc` (set when the last `characters` row with this Lodestone id goes away, cleared when one
  comes back).
- `REQUIRED_SCHEMA_VERSION` → 18.

A player's reach on a fight = the best `character_progress` row over the characters currently in `characters` for
that player (join on `lodestone_id`). Unlinked rows are never read for a player. The minute loop purges
`character_progress`/`character_scans` rows whose `unlinked_utc` is older than `prog_cache_days` (default 30).
Where a character is deleted today (`delete_character`, `complete_claim` taking it from another player), set
`unlinked_utc` when no row with that Lodestone id remains.

### The lookup (`bot/prog_map.py`, replaces `prog_lookup.py` for registration)

1. **Identify** (existing `characters.refresh`): FFLogs id from the Lodestone id.
2. **Kills**: one query aliasing `encounterRankings(encounterID, difficulty)` for every encounter of every tracked
   fight. `totalKills > 0` on any of a fight's encounters (on the last part, for a split fight) → cleared; `kills` = the sum; the newest `ranks[].report`
   gives `best_report`/`best_fight_id`. (~1 point per encounter id.)
3. **Report list**, only if some tracked fight is uncleared: page `recentReports(limit:100, page:1..5)` with
   `code startTime zone{id}`, newest first. On a refresh, stop at `newest_report_start`. (2 points per page.)
4. **Pulls**: for reports whose zone belongs to an uncleared fight (or has no zone), read `fights(killType:
   Encounters)` with `id encounterID difficulty kill lastPhase lastPhaseAsAbsoluteIndex lastPhaseIsIntermission
   fightPercentage friendlyPlayers`, 10 reports per query. (1 point per report.)
5. **Best pull per uncleared fight**: rank pulls of the fight's encounters (and difficulty) by
   `lastPhaseAsAbsoluteIndex`, then lowest `fightPercentage`. For the top 5 in order, read the report's player list
   and take the first pull whose `friendlyPlayers` contains the character (name + server match). A kill found here
   (logs that did not rank) also counts as cleared.
6. **Checkpoint**: cleared → the file's `Clear` index. Otherwise evaluate the file's points on the best pull with
   `progpoints.evaluate`. Points that only use `phase` / `hp` / `time` / `kill` conditions (all dummy files) are
   evaluated on a pull built from the list data (`lastPhase` → phases 1..lastPhase, `fightPercentage` → the last
   HP sample), with no event download. Only when the file has `cast` conditions (UWU) and the best pull is of the
   file's own `encounter_id` are that pull's enemy casts read (`prog_scorer.player_pulls` / `score_pull`, ~2–3
   points); a best pull from another era then falls back to the phase-level points it can prove.
7. Store with "only goes up", update `character_scans`, and keep writing `prog_scores` through
   `progscore.store_reached` for fights with prog point files, so `verified_prog`, `/feedback prog` and the
   demotion code keep working unchanged.

### Jobs and budget

- `register` jobs (verify, backfill) run the full lookup. A new `refresh` reason (migration 0018 widens the
  `prog_jobs.reason` check) re-runs it incrementally for every linked character every `prog_refresh_days` (7), and
  when a character is re-linked after its cache was purged.
- `party_end` jobs keep their own lookup, but whatever they store in `prog_scores` is also raised into
  `character_progress.checkpoint_idx`, so the two never disagree (builder's call, settled in review).
- **Budget guard**: before each `register`/`refresh` job, read `rateLimitData` (believed free; confirm with
  `currentRequest` while building). Run it only while
  `pointsSpentThisHour < prog_register_budget_share` (0.5) × `limitPerHour`; otherwise leave it queued until
  `pointsResetIn`. `party_end` jobs run while under 0.9 × the limit.
- Cost logging: wrap the client so every request's `currentRequest.total` is added up per job and logged
  (replaces the delta method in `apicost.MeteredLogs`). `/debug apicost` runs the new lookup with `persist=False`.

### Showing it

`/feedback prog member` gains a "FFLogs map" block: one line per tracked fight with cleared (×kills) or the best
pull (phase, boss %, date, link) and the checkpoint where known, computed from the player's linked characters.

### Tests

FFLogs fakes as today (`query` + `rate_limit`), with canned rankings/list/fights responses: cleared-everything
character (no list paging), uncleared fight with the best pull in the 3rd report and the character absent from the
top pull, refresh stopping at `newest_report_start`, unlink → player loses the reach but the row stays, purge after
`prog_cache_days`, re-link inside the window does no FFLogs call, budget guard holding a `register` job at 51 %,
only-goes-up on every field.

## Calls made without Emi (check these)

- `prog_cache_days` = 30, `prog_refresh_days` = 7, budget shares 0.5 (registrations) / 0.9 (party end).
- Cache keyed by Lodestone id (the identity the bot already uses), not FFLogs id.
- The map is shown in `/feedback prog member`; no new command.
- Old savage tiers: when their files are removed, rows stay but are no longer refreshed.
- Dummy savage points at boss 75 / 50 / 25 %; ultimates one point per FFLogs phase.

## Left to the builder

- Exact column types and indexes; reading the `fflogs` block (a small loader next to `progscore.load_doc`).
- `fightPercentage` on multi-phase ultimates is the whole fight's %, not one boss's: use it only to rank pulls, and
  check the synthesized-pull evaluation against a few real pulls.
- Matching the character in a report's player list (name + server; FFLogs' server spelling may differ from Lodestone's).
- Whether `prog_lookup.py` is deleted or kept for `/debug apilist`.
