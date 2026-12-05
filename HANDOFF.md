# Handoff: arcadion-organizer-red (FFLogs prog lookups)

Written 2026-12-05 for the next Claude Code session. Read this, then `docs/feedback-and-scoring.md` ("Expectation reports" and the FFLogs lookups) before changing anything.

## The project

- Discord bot (discord.py 2.7.1) that matches FFXIV raid parties for organizer-run events. Repo `emi8emi/arcadion-organizer-red`, owner Emi (São Paulo, UTC-3).
- Postgres. Migrations in `dashboard/server/app/migrations` (0001–0017). `REQUIRED_SCHEMA_VERSION = 17` in `bot/db.py`.
- The OR-Tools solver lives in a separate repo, `emi8emi/arcadion-solver`. It has not been changed for any of this work.
- **Don't work on the web dashboard** unless Emi asks.

## Where things stand

- Branch `party-reached` = **PR #14**, the only open PR. It's 9 commits ahead of `main`, the tree is clean, and everything is pushed. PRs #12 and #13 are merged.
- Tests: **571 passing** on the last full run.
- Run the tests (they need a Postgres server):
  ```
  service postgresql start
  timeout 580 .venv/bin/python -m pytest -q -p no:cacheprovider
  ```
  After a container reset you may need `uv sync`, an empty `raidtest` database and `TEST_DATABASE_URL`.
- A full run takes about 2.5 minutes. Run it in the background and read the log, because the shell's 2-minute timeout will kill it in the foreground.

## Emi's model of prog (keep to it)

- **Selected prog** is what the player claims at sign-up. It is the player's **max**. Nothing from FFLogs ever raises or changes it. Only the demotion rule lowers it, and only temporarily.
- **Reached prog** comes from FFLogs: `prog_scores.confirmed_idx`, which never goes down.
- **Expected prog** is what the solver uses.
- Reports after a party ("Did the party meet your expectations?") calibrate all of this. Consistent reports temporarily place a player one checkpoint below their selection.
- The solver export carries reached prog as `players[].scores.verified_prog`. The solver ignores it for now, and it isn't part of the draft fingerprint. Making the solver *use* it to place players more safely is a future change in the solver repo, and it needs Emi's go-ahead.

## FFLogs work in PR #14

**Job queue.**
- `prog_jobs` (migration 0017) with two reasons:
  - `register`: a newly verified character, all fights. Runs `prog_register_per_minute` (1) characters per minute.
  - `party_end`: queued 15 minutes after a party ends, once for each member.
- Party results go to `party_fflogs`.
- Code: `bot/prog_queue.py`.

**Registration lookup** (`bot/prog_lookup.py`, new; built from measurements on real characters):
1. One list query of the newest `prog_register_scan` (60, max 100) reports with nested `fights(killType: Encounters) { id encounterID kill fightPercentage lastPhase }`. It covers **all encounters at once**.
2. For each fight that has a prog point file, `pick_pulls` takes:
   - the kills, if any (up to `prog_register_kill_pulls` = 5);
   - otherwise the `prog_register_pulls` (30) furthest pulls: highest `lastPhase` first, then the lowest `fightPercentage`.
3. `score_selected` reads only those pulls through the scorer's `player_pulls` and `score_pull`.
   - Pulls the character wasn't in are never scored.
   - If none of the kills included the character, a second round reads their best non-kill pulls.
   - Archived reports are skipped.
   - Pulls already stored aren't downloaded again.

**Party-end lookup** still uses the older `progscore.score_character(count=10, hours=…)` path.
- `finalize_party` stores the highest checkpoint that at least 2 members reached inside the slot window (± `prog_window_margin_minutes`).
- No logs → retry after 120 and then 720 minutes, then `no_logs`.

**Measured FFLogs costs** (budget 3600 points/hour per API client):

| Request | Cost |
|---|---|
| Report info (`masterData`: actors + fights), per report | 3 points |
| One pull's casts/hp events plus its phases | about 4–6 points |
| Report list *with* nested fights | about 1 point per report, regardless of pull count (90 reports with 3,140 pulls = 92 points) |
| Plain report list | about 2 points per 100 reports |

- The old "newest N reports, read each" approach cost 277–438 points per character, for UWU alone.
- The new flow is estimated at ~62 for the list plus ~7 per cleared fight. **This hasn't been measured yet.** Emi was asked to rerun `/debug apicost` on the same three characters.
- FFLogs `Report.fights` takes only `difficulty, encounterID, fightIDs, killType, translate`. **There is no phase filter**, so phase picking happens on our side. `Report` has an `archiveStatus` field, but its subfields are unknown, so it isn't used.

**Debug tools** (organizers only, store nothing, work on any FFLogs character by name + world):
- `/debug apicost <name> <world> [reports] [scan]`: runs the registration lookup and reports the points spent per request kind (`bot/apicost.py`, `MeteredLogs` reads `rateLimitData` deltas).
- `/debug apilist <name> <world> [sizes]`: the cost of the list query alone, per fight and for all encounters.

**Other things in PR #14:**
- Party-reported progress: the "How far did the party get?" dropdown.
- `/feedback prog` (selected / reached / expected, with a stale flag).
- FFLogs outage tracking (`service_status`) and a one-time notice to organizers in the reminder channel.
- `/debug score` now only records reached prog.

## Next steps (agreed or offered, not started)

1. **Hourly budget guard.** Before each `register` job, check `rateLimitData`. Only run registrations while under ~50% of the hour, so `party_end` lookups are never starved. This was offered and Emi seemed in favour, but hasn't confirmed. Ask, or build it if the measured costs are still high.
2. **Confirm the new registration cost** from Emi's `/debug apicost` reruns. Adjust `prog_register_scan` (all three test characters found their top phase within 30 reports) and `prog_register_pulls` if needed.
3. **Maybe move the party-end lookup to the cheap list.** It still reads up to 10 reports in full. The same list-then-pick approach, restricted to the slot window, would be cheaper. Not discussed yet.
4. **Earlier offers Emi never answered:**
   - a signup change log;
   - a marker for players with closed DMs;
   - an "I can help" signup option;
   - helper load/fairness;
   - a solver "Run draft" button;
   - an organizer override for how far a party got;
   - a dedicated warnings-channel setting (the reminder channel is used for now).

## Rules for working here

- **Don't modify** `bot/prog_scorer.py`, `bot/progpoints.py` or `bot/fflogs_api.py`. They are copied unchanged from a standalone scorer package. Wrap them; `prog_lookup.py` calls their functions directly.
- Tests use fakes, not the real API:
  - FFLogs stand-ins with `query` and `rate_limit`;
  - the scorer stubbed by monkeypatching `prog_scorer.score_player_async`, `player_pulls` and `score_pull`;
  - helpers in `tests/conftest.py` (`run_async`, `make_run`, `organizer()`, `fill_one_party`, …) and `tests/test_progscore.py` (`synced`, `add_char`, `make_state`).
- Discord limits that have bitten before: at most 25 options per select, no duplicate option values, at most 2000 characters per message.
- Git:
  - Commit on `party-reached`, push, and update the PR #14 body with `gh api -X PATCH repos/emi8emi/arcadion-organizer-red/pulls/14 -F body=@file`.
  - End commits with the `Co-Authored-By` / `Claude-Session` lines the session gives you.
  - Only push or open PRs when Emi asks or the work is a continuation of the open PR.
- Working with Emi:
  - She wants pushback and questions, not agreement ("Authenticity isn't contrarianism").
  - She likes text emoticons (:D).
  - She likes a short "🇨🇳 Chinese Corner" footer (a word or two with pinyin and meaning, plus a related sentence).
