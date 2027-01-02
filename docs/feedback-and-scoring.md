# Feedback, scores and prog

How party feedback, FFLogs prog and player scores are collected and what reaches the solver. Config keys are listed in the [README](../README.md#settings).

## Scores

Each exported player carries `scores` (reliability, consistency, skill, each 0..1, 0.5 = neutral; `bot/scores.py`). Reliability is
provisional: (parties played + 1) / (parties played + no-shows + 2), where a no-show is a swap or removal with the reason
"Did not show up". Consistency and skill are neutral until the FFLogs scorer and a skill measurement feed them. **Scores are
left out of the fingerprint** on both sides, so a score change never makes a draft stale, while helper grants, the helper
role and support needs do. The solver turns reliability and consistency into soft costs (its CONFIG.md).

## Expectation reports: did anyone hold the party back?

Party feedback is no longer about liking a party. After a party ends the bot asks one question, and only
players who fell short of expectations are named. (The older 👍/👎 party ratings, tagged feedback and per-player votes stay in
the database for pair-compatibility work later, but nobody is asked for them and they are not exported unless
`export_votes` is true.)

* **Who can answer:** players in the same confirmed party of a slot that has ended, until the party's thread is
  deleted (`thread_cleanup_days` after the end, default 2, or earlier with `/debug cleanup`), or within `vote_window_hours` after the end when threads
  are kept (`thread_cleanup_days` 0). Press "Rate party N" in the party's thread (the button id is unchanged), or use `/rate` if that message is lost.
* **How:** an ephemeral message (wording in `bot/views.py` `RATE_TEXT`: gameplay, not the vibes; confidential) with
  **All good** (one tap) and **I have notes**, a form: who (any member, yourself included), why (not ready / didn't know the fight, tired or not focused,
  late, left early or no-show, needed more helpers, caused a lot of early wipes, something else) and optional details.
  Naming a player again replaces your earlier report on them; one reason per submit. **All good** removes your reports for the party (after asking).
* **Party result:** derived from the dropdown below (the furthest point at or past the party's target = reached),
  saved apart from the held-back answer (migration 0015). The dashboard's party page shows the counts.
* **Progress when FFLogs can't say (migration 0016):** the same message has an optional dropdown, "How far did the party
  get?" (the fight's checkpoints; with more than 25, the 25 around the target). The party's value is the **most common
  answer** (a tie goes to the lower checkpoint). It is labelled **mixed** (answers differ, not trusted), **single**
  or **agreed**, and always as players' claim until FFLogs can check it, so misuse shows up as a spread on the
  dashboard party page ("#4×2, #7×1"). `/feedback prog` marks FFLogs data older than `fflogs_stale_days` (3), or scored
  with older prog points (the file changed since), as stale and then says the selection is unverified. It also queues a
  lookup for that character (prog points changed: a full read; only old: the incremental refresh), unless one is
  already waiting; the "⏳ FFLogs check queued" line shows it, and running the command again later shows the result.
  Since the export's `verified_prog` comes from these numbers, the same recheck runs when a player opens the signup
  menu (`/availability`, except availability-only runs), and for everyone signed up to an open run when the bot starts
  and whenever a fight's prog point file changes (the minute loop watches the files; an edit to conditions takes
  effect without a restart). A refresh is not queued again while the last full read or refresh is younger than
  `fflogs_stale_days`, so someone with no new logs is not asked about again and again. FFLogs calls are recorded in `service_status`; when it keeps failing for
  `fflogs_alert_minutes` (60) the bot posts once in the **reminder channel** ("FFLogs has not been answering since…"),
  retries every `fflogs_probe_minutes` (10) and posts again when it answers. Only FFLogs-derived prog is ever
  marked as verified; a player's answer never overwrites it.
* **Automatic FFLogs lookups (`bot/prog_queue.py`, migration 0017):** a job queue, worked once a minute in its own loop
  (so a slow FFLogs never delays reminders). It needs `fflogs_client_id` / `fflogs_client_secret`; `prog_jobs_enabled`
  switches it off. Reached prog is stored in `prog_scores` and only goes up; the prog a player *selected* is never changed.
  * **The prog map (`bot/prog_map.py`, migration 0018):** every fight with a prog point file is mapped per
    character. Each file's `fflogs` block lists every expansion's version of the fight (UWU: 1074, 1061, 1048, 1042)
    with its zone, and the savage difficulty (101); a fight FFLogs splits in two (M12S: Lindwurm, then Lindwurm II) is
    one file whose encounters carry a `part`. The bundled files cover every ultimate and the AAC Heavyweight savage tier;
    all but UWU are placeholders (one point per FFLogs phase, or boss below 75 / 50 / 25 %) for the editor to refine.
    1. **Kills** (lifetime): one query asks FFLogs' rankings for every encounter of every fight, about 1 point each
       (about 22 in all). A kill of any version (of the last part, for a split fight) means cleared, checkpoint Clear.
    2. **Uncleared fights only:** the newest 500 reports are listed (2 points per 100; FFLogs allows no more), the pulls
       of the reports in those fights' zones are read (1 point per report), and the furthest pull (later phase, then
       lower boss %) that the character was really in (checked by name and world in the report's players, 1 point per
       report, at most `prog_best_pull_candidates` (25) reports per fight: shared logs hold many other groups' pulls) is then scored by the full scorer
       (boss casts, HP and phases, as `/debug score` and the party-end lookup do; about 3–4 points), as the version of
       the fight it was pulled in and, for a split fight, against its own part's points. The checkpoint is the higher of
       that and what the pull's phase and boss % alone show. A kill found in a report counts as cleared even when it did not rank.
       Archived reports are skipped (FFLogs rejects a whole request for one, so that batch is read again one report
       at a time). For a split fight a pull of a later part always beats one of an earlier part, even a kill.
    3. Measured on 2026-12-05: 22 points for a character who cleared everything, 30 for a light one, 193 for a heavy
       progger (500 reports listed, 129 read, two fights fully scored).
    * **Storage:** `character_progress` (per Lodestone id and fight: kills, cleared, the best pull, the checkpoint) and
      `character_scans`. Everything only goes up, and is mirrored into `prog_scores`, so `verified_prog`,
      `/feedback prog` and the demotion rule work as before. The one exception: each row remembers which prog points
      its checkpoint was scored with (`points_hash`), and a **full** read (registration, or the one `/feedback prog`
      queues) made with changed points replaces the checkpoint, in the map and in `prog_scores`, even when it is
      lower, so a reach inflated by older points can drop, but only if it re-read the report the old best pull came
      from; a best pull older than the newest 500 reports, or in an archived report, cannot be rescored and is kept.
      Either way the full read marks the row with the current points, so it is not asked about again. "Scored with
      older prog points" is judged from this mark (prog_scores' own record is rewritten by every lookup, so it is only
      the fallback for rows with no mark yet). An incremental refresh only sees new reports, so it
      keeps the max and leaves the row due a full read. A player's reach is read only through the characters they
      have linked **now**: removing a character takes its progress away from the player at once. The rows stay cached
      for `prog_cache_days` (30); linking the character again within that time (by anyone) costs no FFLogs points; its
      `prog_scores` are rebuilt from the cache. A character FFLogs does not know (or hides) is asked again only at the
      next recheck.
    * **Jobs:** a newly verified character gets a `register` job; there is no scheduled refresh: a character is looked at
      again (an incremental `refresh`: reports newer than the last scan, plus those of the day before the newest one
      it saw, which may have been a live log still uploading) when its player signs up or a prog point
      file changes while they are signed up (see the stale-prog recheck above). `prog_refresh_days` (0 = off) brings
      back a scan of every linked character that often; a new prog point file queues `register`
      jobs for characters with nothing mapped on it. `prog_register_per_minute` (1) per minute. **Budget guard:**
      registrations and refreshes run only while this hour's points are under `prog_register_budget_share` (0.5) of
      the limit, party-end lookups under `prog_party_budget_share` (0.9). Each scan logs its cost. Each party-end
      lookup logs its steps as `party-end search of party <id> (<event> <slot>): …`: the report found and through
      whose character, "nothing in the slot window yet" with the next try, alts skipped for the budget, giving up,
      and the result (checkpoint reached, members with logs).
    * Reached prog never changes the selected prog: the selection stays the player's max and is only lowered by the
      demotion rule. The solver export carries the reached checkpoint as `players[].scores.verified_prog` (null if
      unknown); the solver ignores it for now, and it is not part of the draft fingerprint.
    * `/feedback prog member` ends with the player's **FFLogs map**: one line per fight, cleared (×kills), the furthest
      checkpoint with its boss %, date and report link, or no logs. While a lookup for one of the player's characters is still waiting
      (registration, refresh, or a party-end lookup of that fight) a ⏳ line says so, with how many scans run
      first and whether it is retrying after an FFLogs error.
  * **`/debug recheck [member] [content]`** (organizers): the stale-prog recheck by hand. With a member it queues what
    `/feedback prog` would and says for each of their characters whether a lookup was queued and why (scored with
    older prog points, last checked N days ago, up to date, a lookup already waiting, looked at recently and nothing
    new…). Without one it rechecks everyone signed up to an open run now, as a prog point change does. Every queued
    recheck is logged (`FFLogs recheck queued for <character> … [feedback prog | signup | bot start | prog points
    changed | debug]`), a changed file logs `prog points of <fight> changed`, and each pass over the signed-up
    players logs a summary line.
  * **`/debug apicost <name> <world>`** (organizers, FFLogs configured): runs the prog map scan for any FFLogs character
    (registered with the bot or not) from scratch and reports the points spent per request kind (FFLogs' own
    per-request figure, so other users of the client do not count), reports listed and read, the result per fight, and
    how many registrations fit in the hourly budget. It stores nothing.
  * **`/debug apilist <name> <world> [sizes]`** (organizers): measures what listing the newest N reports (default 30, 60
    and 90) costs when every report carries its pulls of the fight (`fights(encounterID)` with `kill`, `lastPhase`,
    `fightPercentage`), and shows how many reports had pulls, the top phase and whether the fight was cleared. Stores nothing.
  * **Party ended** (button, or the automatic end): one search for the party, `prog_party_delay_minutes` (15) later,
    reading only pulls inside the party's window: from the earlier of the slot's start and **🎮 We started** to the
    real end (**🏁 Ended now**, else the end), ± `prog_window_margin_minutes` (30). A margin stops at a party
    with a player in common right before or after (its end, its 🎮 or slot start), so back-to-back parties don't take
    each other's pulls; the party's own time is never cut. A report counts when it ran into the window, so one log
    for the whole evening that started hours earlier is read.
    * **Who is looked up:** the characters the members brought, the one FFLogs found most often before first
      (`fflogs_find_stats`, by Lodestone id; someone never tried counts as even). The first whose reports have the
      party's pulls ends the listing: that report has everyone in it, so the other members are scored from it without
      a listing of their own, on whichever of their linked characters are in it (not only the one they picked). A character FFLogs doesn't know (or hides) is passed over, not retried.
    * **Alts:** when nobody's brought character turns anything up, the members' other characters are tried, but only
      while this hour's party budget (`prog_party_budget_share`) still covers every party waiting to be searched, at
      `prog_party_search_points` (30, a rough figure) each, on top of this one.
    * **Party Finder players:** last, the characters named on the party's PF seats (🧾 PF player, below). They are only
      listed to find the log; their own prog is not stored.
    * **Is it this party's log?** Each report found is read once more (who played in its pulls of the fight inside
      the window) and the party's **expected players** in it are counted: a member counts once when any of their
      linked characters is there, a PF seat when its character is. Below `prog_party_min_members` (4) the report is
      someone else's (a member playing with another group) and the search goes on to the next character. The
      result is **sure** from `prog_party_sure_members` (6), else **unsure**; stored as `party_fflogs.confidence`,
      `expected_found` and `report_code`, with one `party_fflogs_members` row per member (in the log or not). When the
      last try finds no such report, the one with the most of the party in it (at least 2 known players, one of them a
      member) is **asked about** instead (`party_fflogs_maybe`, migration 0036): the notice lists who of the party is in
      it, who isn't, who has no linked character, and who else is, with **✅ Yes, it's ours** (it is read like a link
      given by hand) / **❌ Not ours** (not offered again). Nothing is read from it before ✅; the first answer counts.
      Only pulls of the accepted reports (`party_fflogs_reports`: the search's, or a link given by hand) make the
      party's result, so pulls stored by a prog map scan or `/prog` from another group don't. Each report's players
      are read once per search; a player FFLogs gives no world for matches by name, as in the scorer. A PF seat
      naming a member's own character isn't counted twice.
    * **Live logs:** a pull FFLogs still marks as going (`inProgress`) is not scored, by any read: half a pull would be
      kept for good. When the party's log has one, the search runs again 10 minutes later and posts nothing until then.
      One that started over 30 minutes ago had its upload cut off, and is scored as far as it goes.
    * **Several logs** (a break, or two uploaders): every report with enough of the party in it counts, and the furthest
      point over all of them is the result. One uploaded after the search is not looked for; 📎 adds it.
    * **Nothing found:** searched again after 2 h and 12 h (`prog_party_retry_minutes`, logs not uploaded yet), then
      recorded as no logs. **FFLogs trouble** delays the search 10, 20, … minutes (at most 2 h) and gives up after
      `prog_job_max_errors` (12) failures in a row.
    * **Split fights** (M12S): each part's pulls are scored against that part's points; a later part counts every point
      of the earlier ones as reached.
    The party's **furthest checkpoint** is the highest one at least two members reached in the window (one is enough
    when only one has logs); a member counts through any of their characters.
  * **🏁 Ended now** after the search: a waiting search gets the wider window and runs 15 minutes after the
    press (so the last pulls are uploaded); a finished one runs again. Pressed once per party.
  * **Organizers' channel** (no pings; posted by the FFLogs minute loop, once per stored result): how far the party got ("12: P5 Fresh", as in the menus),
    how many expected players were in the log (an **unsure** result says it may not be this party's and asks for the
    right log link), who was not found and why (no linked character, or none of theirs in the log), up to 5 report links and the party's thread, with **✅ Correct** / **❌ Wrong** (the latest
    press is stored with who and when, `party_fflogs.verdict`). When nothing was found it says so, and **📎 Add log
    link** takes a link an organizer found by hand (also offered on a found result). It is checked first with one
    FFLogs call: refused when the report can't be opened, or has no pulls of the run's fight during the party's window.
    All of the party's linked characters in those pulls are then read from that report only (`prog_jobs.report_code`, no
    retries) and the result is recomputed and posted again; with none of them in it the link is kept as
    **unconfirmed**. Stored: `manual_link`, `manual_by`, `manual_utc`, `manual_check` (checking / ok / unconfirmed). A new result (after 🏁) is posted again and needs a new check; a hand-added link is kept. Organizers only;
    the buttons survive restarts. Results stored before migration 0023 are not posted.
  * **🧾 PF player** (party message, shown while the party has PF seats; party members and organizers): pick the seat,
    type `Name Surname@World`; checked on the Lodestone and stored on the seat (`party_pf.char_name`, `char_world`,
    `lodestone_id`, who and when), with a line in the thread. An empty name clears the seat's character. A character
    that is any linked character of a party member, or already on another PF seat, is refused. Adding the seat stays an organizer's edit (players ask
    with 🚩 Request help).
  * **`/fflogs test`** (anyone; only with `FFLOGS_TEST_COMMAND=1`, off by default): a private setup to test the check on any group, Party Finder included. Pick the
    fight, who else is playing (Discord members; who brings which character, mains by default), PF players as
    `Name Surname@World` (Lodestone-checked; ➖ PF player removes them; a member's character or a PF player already
    added is refused, and a member picked after their own PF entry stops ▶ Starting now) and optionally what you're testing (a normal run, a different character, a member with no linked
    character, a PF player, nobody uploading logs, logs uploaded late), then **▶ Starting now** and **🏁 We're done**
    (a test ends by itself after 4 hours). Members without a linked character are named in the setup, and starting
    with fewer than `prog_party_min_members` known players asks "Start anyway?" once. **✖ Cancel test** (the tester or an organizer, while it runs) deletes the
    test party: nothing is searched, posted or counted. The party is a real one in the server's hidden test event
    for the fight (`runs.is_test`; left out of event lists, `/myschedule`, auto-end, rating prompts, trust and the
    dashboard; no play time), so the same search, confidence check and notice run. The result (and the ⏰ of a
    test that ended itself) is posted in the server's parties channel, never where the command was typed, mentioning
    the tester (who may use ✅ / ❌ / 📎 on it), with a "🧪 Test by" copy in the organizers' channel; without a parties
    channel the command refuses to start. Members' reached prog can rise from a test, a 📎 link included: it is real
    play, and checking that is part of the test. The log is
    searched for once (no 2 h and 12 h retries), 15 minutes after the end or right after **🔎 Look now**; one uploaded later goes in with 📎. One running test per player:
    typing the command again while it runs brings its message and buttons back (private messages can be dismissed or lost).
    **🕘 Already played** tests a party from the last 7 days whose players forgot the command: a log link gives the
    fight, start and end (`bot/fflogs_past.py`: the linked pull's party, else the last one in the log; the tester must
    be in it), the players are still picked by hand, and **▶ Look it up** searches right away. The search doesn't use
    the link; the result says whether it found that log (`fflogs_tests.given_code`, migration 0038).
    Picking someone already in another player's running test shows a warning in the setup (one test per group is
    enough; two post two results for the same log) but doesn't stop the start.
  * **Undo** of an ended party drops its waiting lookups and its result; the next end looks everyone up again. An
    automatic end can't be undone (it would end again at once): 🏁 is the way to record a later end. It is shown on the dashboard party page next to the players' answers, with
    "⚠ players said more than FFLogs shows" when they overshoot (the misuse signal), and in `/feedback prog`.
  * FFLogs failing keeps the job queued and retried 10 minutes later; the outage notice above tells the organizers.
* **Storage (migration 0014):** `party_holdbacks` (one row per reporter, player and reason; kept when the party is
  deleted, with the reporter's name, which only the database holds) and `party_wrapups` (who answered, yes or no).
* **Organizers:** `/feedback summary` shows per player how many different players named them for each reason and
  whether they said so themselves. `/feedback player [player]` lists the reports with their notes, never the reporter,
  and lets you **Flag as needing support** (the organizer's decision; reports only suggest it) or **Dismiss** one that looks like misuse (it stops counting everywhere but stays on record; **Restore** undoes it).
  The `/run hub` overview adds "💡 Consider flagging <player> as needing support" when `holdback_suggest_reporters` (2)
  different players named them for not ready / needed more helpers / early wipes, or they said so themselves, and they are not flagged yet.
* **Scores (`bot/scores.py`):** reports lower the player's score towards the solver, only reports from *other* players
  count (a self-report never lowers your own score), only after `holdback_min_reporters` (2) different players, each by
  `holdback_weights[reason] * 0.1` fading linearly over `vote_expiry_days`: skill (not ready, needed helpers, early
  wipes; capped at -0.35), consistency (tired; -0.3) and reliability (late, left early, no-show; -0.3). Dismissed
  reports are ignored. Scores stay out of the draft fingerprint.

* **Temporary demotion (`votes.demoted_players`, used by the export):** a player is placed one checkpoint below the prog
  they chose when other players reported them for the mechanics (`demote_reasons`: not ready, early wipes) in one party
  (`demote_one_party_reporters`, 4 different players) or in several (`demote_multi_party_reporters` 2 in each of
  `demote_multi_party_count` 2 parties), for this fight. It lifts after `demote_recover_parties` (2) parties that ended
  after the last such report and got none, and dismissing the reports lifts it right away. Helpers are never demoted.
  The export warns which players were moved and why, and the changed prog makes an existing draft stale (re-export).
  Support (the organizer's flag, suggested from 2 reporters) is the first step; this is the second.
* **Seeing it:** `/run hub` lists players currently placed lower ("⬇ … clean parties 0/2"). `/feedback prog member` shows one
  player's **selected** prog, what **FFLogs** shows they reached per verified character (highest confirmed and latest run, from
  `/debug score`), the **expected** prog the solver uses and why, a ✅/⚠ check of the selection against FFLogs, their reports
  and support flag. `/debug score` only records the reached prog
  (`prog_scores`); it never changes the prog a player selected, so the two can be compared.

## Older ratings (kept, not asked for any more)

* **Who can rate:** players who were in the same confirmed party of a slot that has ended (its start plus
  `minutes`, or `actual_minutes` if the slot ended early), until its thread is deleted (`thread_cleanup_days`), or
  within `vote_window_hours` after the end when cleanup is off.
* **Storage (migration 0005):** `party_ratings` is append-only (the latest row per voter and party is current);
  `party_feedback` has one row per player named. A player swapped out of a party takes their ratings and the
  feedback they gave or got for it with them. The old per-player `votes` table is no longer written, but its
  rows still count until they pass `vote_expiry_days`.
* **Into the solver (only when `export_votes` is true):** for each directed pair (voter, player) the bot adds up three things and exports one entry
  `{"from", "to", "vote": "like"|"dislike", "weight"}` (`weight` is left out when it is exactly 1, so data with
  only old votes exports exactly as before):
  1. an old per-player vote, +1 or -1;
  2. an **inferred** like or dislike: how much better (or worse) the voter rated the parties that had the
     player than the ones that did not, `(mean with - mean without) / 2` with 👍 = +1 and 👎 = -1, times
     `n / (n + compat_prior)` where `n` combines both sample sizes. It needs `compat_min_parties` (3) rated
     parties together and at least one without; someone who rates everything alike, or only ever plays with
     the same people, infers nothing;
  3. **tagged feedback**, a dislike of `feedback_weights[category]` that fades linearly to 0 over
     `vote_expiry_days`. Defaults: toxic 1.0, communication 0.5, late or no-show 0.2, performance 0,
     other 0 (lateness belongs to reliability and performance to skill scoring, so they count little or not at all
     here). Feedback that names nobody has no effect on the solver.

  The sign of the sum picks like or dislike; a like weighs at most 1 and a dislike at most 3. Everything is read as
  of the day's snapshot time, drops anything older than `vote_expiry_days`, and keeps only pairs where both
  players are in that export, so a rating cast after the cutoff never changes that day's export, fingerprint or
  import. The solver multiplies its `like` and `dislike` weights by each entry's `weight`.
  Inferred scores start weak and sharpen as ratings build up; "liked" also reflects how the fight went, which the
  bot cannot separate.
* **Organizers:** `/votes summary` still shows the older per-player votes.

**Privacy, honestly.** Players never see anyone's ratings, and organizers using the bot see aggregates and
anonymised notes only (a note's wording can still give its author away). But the exported signups file contains
raw `from`/`to` entries, including the inferred and tagged ones, because the solver reads them. Whoever holds an
export (it is also saved in `exports/` on the bot's machine) or runs the solver can see who rated whom. Hiding the
direction would need an aggregated pair format and a small solver change. That is left for you to decide.

## Prog points and FFLogs scoring

A fight's checkpoints live in `prog_points/<SHORT>.json` (written by the prog point editor) and the bot syncs them
into the database on every start, moving stored numbers (players' prog, snapshots, party targets, scorer results) to
the new numbering by phase and name. Every fight gets a final `Clear` point automatically. The scorer reads a
player's FFLogs reports, works out which prog points they reached and stores the highest. A point tagged `cleanup`
does not change the reached prog; it is a mechanic players have to clear reliably, checked for seating (see cleanup
passes below). Points tagged `enrage` are the only ones the solver may bump a player from, to the first checkpoint of
the next phase (an untagged phase end gets no bump; the tags go to the solver in the export, so adding one makes an
existing draft stale). Setting `DEBUG_COMMANDS=1` adds the organizer testing commands
`/debug score` (run the scorer for a member and store the highest prog they reached, and show how often they got past
each cleanup point; their selected prog is not changed), `/debug setprog`, `/debug sync_checkpoints` (re-read
the file now) and `/debug complete` (mark approved slots as ended so voting can start); the party-thread
testing commands (`/debug parties`, `/debug clear_day`, `/debug cleanup`) are in [running-events.md](running-events.md).

## Prog trust: where the solver may seat a player

Some players select a prog point above what they have reached. The export does not change the prog they selected;
it adds two numbers to each player's `scores` (left out of the fingerprint, so trust never makes a draft stale):
**`ready_prog`**, where the player belongs, and **`max_prog`**, the furthest the solver may seat them. The solver
never goes above max and charges `unready` per checkpoint above ready, so a "try" between them is only used when it
fills a party. Code: `bot/trust.py`; design: `docs/superpowers/specs/2026-12-05-prog-trust-design.md`, seating from
`docs/superpowers/specs/2026-12-10-trust-seating-v2-design.md`.

**The logs (`L`)** are the export's `verified_prog` (the furthest checkpoint FFLogs confirms), lowered by rust. Without
it (no character, no logs, not checked yet), `L` is the furthest checkpoint the player's finished bot parties on the
fight reached (as non-helper); with no such party the claim stands, and the party-end check tests it later (see trust
events). A claim at or below `L` stands.

| trust | normal seat (ready) | may try (max) |
|---|---|---|
| low (< 0.4) | `L` | `L+1` |
| medium | `L+1` | `L+2` |
| high (≥ 0.7) | `L+1` | `L+2`, cheaper |

Never above the claim. For low and medium, every unproven checkpoint tagged `cleanup` passed on the way
(`L <= cleanup < seat`) costs one step: a normal seat becomes a try, a try is not allowed. High trust ignores cleanup,
and its tries cost the solver less: the export adds `scores.unready_scale` (`trust_high_unready_scale`, 0.5), which
multiplies `unready`.

**Cleanup passes** (`bot/cleanup_passes.py`; design `docs/superpowers/specs/2026-12-10-cleanup-passes-design.md`).
A cleanup is **proven** when the player has cleared the fight, when their FFLogs logs (before rust) are at least
`cleanup_proven_distance` (3) checkpoints past it, or when they got past it `cleanup_passes_needed` (3) times (pulls
they were in that reached any later checkpoint, a later phase or a kill; failures do not count and passes never
expire; party-level, so a player carried through counts). For low and medium, the first cleanup below `L` that is not
proven caps `L` at it (seated as still progging it; the `Trust:` line says e.g. "Nails passed 1/3"), and proven
cleanups cost no step. Passes are counted by the FFLogs scan: pulls that ended in a later phase count free; pulls that
ended in the cleanup's own phase are scored (casts), furthest first, until enough passed, one did not, or
`cleanup_score_cap` (10) were scored for the fight; a cleanup right before a phase change is never scored (the
summary already shows it), and new player-list lookups stop at `prog_best_pull_candidates` reports. A read that found
no pull of the character leaves the counts as they were (not counted). The party-end lookup adds passes from the pulls it scores. A pull is stored once
per report (`cleanup_passes` table), and pulls starting within a minute of each other are one pull uploaded in two
logs: they count once (`pulled_ms`, migration 0037). Counts are valid for one version of the prog point file and its cleanup tags: until a full
read has counted them (a signup recheck), or after the file changes, the player is seated as without counts. The scan
reads at most 500 reports, so older passes are not seen.

- **Grace:** until a player has finished `trust_grace_parties` (3) parties on the fight as non-helper, the claim is
  never capped (max = claim), but ready is the table's, so the solver still prefers the normal seat. One finished party
  in which they were reported ends grace: a report that was not dismissed, with a reason in `demote_reasons`, from at
  least `holdback_min_reporters` (2) other players. The export's `Trust:` line says "grace".
- **Momentum:** not having played the fight for `trust_momentum_days` (30) judges a claim above `L` one band lower.
- **Rust** (measured at the day's snapshot): days since the player last played the fight (newest pull, kill, best
  pull, FFLogs-confirmed pull or ended bot party): 45 / 90 / 180 days → 1 / 2 / 3 checkpoints down (`rust_days`); no
  report of anything for `rust_inactive_days` (14) → one more. 10+ kills cap it at 1 checkpoint ("just short of
  Clear"), 1–9 kills at 2 (`rust_cap_experienced`, `rust_cap_some`). The first step comes after momentum (30), not on the
  same day, so a player away for longer drops one checkpoint at a time. Rust lowers `L`; the table then applies from
  there. Playing again clears it; nothing is stored.
- Helpers are never lowered.
- **Drops** stop at the lowest checkpoint the player picked at signup, wherever trust or a report puts their ready prog
  (the export sends the count from their prog, `scores.drop_checkpoints`). Ready below that floor: nothing lower than
  ready.

**Trust** is a number per player and fight: `(prior × k + sum of events) / (k + events)`, `k` =
`trust_prior_weight` (3). The prior is the player's average on their other fights (0.5 for a new player), so a
player trusted elsewhere starts high and one failure drops them to medium; a new player reaches high after two
good events. Events, at most one per run and kind:

- **1, backed claim:** at a snapshot the claim was at or below the FFLogs-confirmed checkpoint, or FFLogs confirmed it
  within `trust_confirm_days` (30). Nothing for an easy claim: more than `trust_easy_claim_below` (2) checkpoints below what
  FFLogs already showed at the snapshot.
- **0, unbacked claim:** 30+ days later FFLogs still does not show it, though the player has played the fight since.
- **1, party held up:** an ended party whose party-end FFLogs check (one uploader is enough) reached the party's
  target, while the player's claim was not backed by their own logs. This is how players without logs earn trust.
  Not for a member the party's log doesn't have when a not-dismissed "Late, left early or no-show" report names them
  for that party (a party checked before `party_fflogs_members` existed keeps the old rule). Test parties
  (`/fflogs test`) never count.
- **0, held the party back:** a report that was not dismissed, `not_ready` or `early_wipes` (`needed_helpers` 0.5). A
  party that fell short does not count against anyone without a report.

Organizers see and override it with `/trust player [content] [level]` (high / low / auto). The export reply lists
everyone seated below their claim, with the reason.

### Recording for later

Trust looks at the furthest pull ever. Simulations say that how often a player recently got to a checkpoint predicts a
party better, but there are too few real parties to tell. Until then the bot records (`bot/trust_records.py`, migration
0043) and nothing reads it:

- **`fflogs_pulls`**: every pull of a mapped fight the lookups download anyway, per character, with phase, boss %, length
  and, for pulls that were scored, the checkpoint. It costs no extra FFLogs points. `present` is empty when the report's
  player list was not read: the report is the character's, but they may have sat out that pull. Forgotten with the
  character (`prog_cache_days` after unlinking). Older pulls come in only when a character is read in full again.
- **`party_forecasts`**: when a party starts, for every member their prog, logs, ready, max and trust, with the version of the
  rules (`trust.RULES`; change it when the rules change). Compare with `party_fflogs.reached_idx`. Members swapped in later
  have no row.

After about 40 finished parties: compare trust's forecast with a count of recent reaches at similar targets.
