# FFLogs party check: who's in the log, how sure, and a player test command

## Why

Over the holidays organized raids are hard to schedule, so the FFLogs party check (party ends → find the party's
log → how far it got) gets little real use before events depend on it. Players should be able to test it on any
group they play with (Party Finder included). The tests also showed a real gap: the check accepts the first report
it finds with pulls in the party's window, even when it belongs to another group, and it only needs 2 members to
agree. Two members could easily be playing together in a different party.

## Goals

1. **Search order, events and tests alike:** each member's signup character → that member's other linked
   characters → Party Finder characters stored on the party.
2. **Confidence:** a report counts by how many of the party's expected players are in it.
   - 6+ → **sure** (posted as today);
   - 4–5 → **unsure** (result kept, tagged unsure, and the 📎 log-link request is asked for);
   - ≤3 → **not this party's log** (keep searching; finally "no logs", which already asks for a link).
   - Thresholds in `config.json`: `prog_party_sure_members` (6), `prog_party_min_members` (4).
3. **PF characters on real parties:** a PF seat (`party_pf`) can hold a real character (name + world, checked on
   the Lodestone). Any party member can fill in the character of an *existing* PF seat from the party thread; the
   thread shows who did. Adding the seat itself stays an organizer action (members ask with the existing 🚩 request).
4. **No-show rule:** a member gets no prog credit from a party (the trust credit for "party reached its target")
   when none of their characters are in the log **and** they were reported as a no-show (a rating report
   `late_noshow`, or a `party_changes` row with reason `no_show`). In the log → the log wins. Not in the log without
   a report → unchanged (they may have played a character the bot doesn't know).
5. **`/fflogs test`:** a player builds a test party and the real check runs on it, end to end.

## Non-goals

- PF characters' prog is not stored (they are not players in the bot). They help find the log and count toward
  confidence; the party's reached checkpoint still comes from members' characters, which get scored against the
  found report as today.
- No change to how a single character's reached prog is scored, or to the solver.
- No dashboard web work.

## Anti-goals

- A test party must never show up where players or organizers plan real events: hub, dashboard, `/run` lists,
  `/myschedule`, signups, exports, rating prompts, scores, reliability, trust, holdbacks.
- A sure result must never come from a report with fewer than `prog_party_min_members` expected players.

## Approaches

- **A. Hidden test event per server (picked).** `/fflogs test` makes a real party inside one hidden test event per
  server, so the same search, confidence check, notice and 📎 request run. Cost: every place that lists events
  (18 queries in `bot/db.py` that read `runs`, 1 in the dashboard server) must leave test events out, and the
  result must reach the tester.
- **B. A separate test check** with no party, replying on the spot. Simpler to isolate, but it tests a copy of the
  flow; bugs in how real parties feed the search would not show.
- Picked A: the point of the test is to show how a real event would behave.

## Design

### Schema (one migration, `0035_fflogs_party_check.sql`; bump `REQUIRED_SCHEMA_VERSION` to 35)

- `runs.is_test INTEGER NOT NULL DEFAULT 0`.
- `party_pf`: `char_name TEXT`, `char_world TEXT`, `lodestone_id TEXT`, `char_by TEXT`, `char_utc TEXT` (the
  existing free-text `name` stays as the organizer's label).
- `party_fflogs`: `confidence TEXT CHECK (confidence IN ('sure', 'unsure'))`, `expected_found INTEGER`,
  `report_code TEXT` (the report the result rests on).
- `party_fflogs_members (party_id, discord_id, in_log INTEGER NOT NULL, PRIMARY KEY (party_id, discord_id))`:
  which members the log showed. PF seats are not rows here.
- `prog_jobs`: room for a PF candidate (`pf_id INTEGER REFERENCES party_pf(id) ON DELETE CASCADE`, nullable;
  `character_id` becomes nullable only if needed for that; builder's call, keep it additive).

### Search (`bot/prog_queue.py`)

1. Candidates in order: `_candidates` (signup characters) → `_alts` (only while the budget allows, as today) →
   PF characters of the party (with a character set).
2. For each candidate's reports in the window, read the report's players once (`PLAYER_META_QUERY % " server"`,
   the call `check_report` already makes) and count **expected players present**: a member counts once if any of
   their linked characters (name + world) is among the report's players in the window's pulls; a PF seat counts
   if its character is.
3. Below `prog_party_min_members` → skip that report (log line names the report and the count) and keep trying.
   The first report at or above it is the party's; members are scored against it as today.
4. A party smaller than the threshold (a 3-person test, say) can never be sure or unsure; it ends as "no logs".
   That is intended.
5. `finalize_party` stores `confidence` (`sure` if `expected_found >= prog_party_sure_members`, else `unsure`),
   `expected_found`, `report_code`, and one `party_fflogs_members` row per member. The "2 members agree" rule for
   the reached checkpoint becomes "members in the log", which by construction is at least
   `prog_party_min_members` (or fewer when only a hand-given log counts; see below).
6. Hand-given logs (📎) keep their path; their result is stored with confidence `sure` when they reach the sure
   count, else `unsure`, the same rule.

### Notices (`notice_text`)

- Sure: as today, plus "(N of M expected players in the log)".
- Unsure: "📜 FFLogs for … reached **X**, but only N of M expected players are in the log, so I'm not sure it's
  this party's. Add the right log link if you have one." with the 📎 button. Same channel as today.
- Test parties: the same text, sent to the tester (see below), not to the organizers' channel.

### No-show rule (`bot/trust.py`, `bot/db.py`)

- The party rows behind trust's "party reached its target" credit leave out a member when
  `party_fflogs_members.in_log = 0` and a no-show report exists for them in that party. Parties checked before
  this change have no member rows and keep today's behaviour.

### PF characters in the thread (`bot/party_views.py`)

- A **🧾 PF player** button on the party thread's controls, for party members only, shown when the party has PF
  seats. It opens: pick the seat (role + label), type `Name Surname@World` (parsed with
  `characters.parse_character`), checked on the Lodestone (`LodestoneClient`); refused with a clear message when
  not found. Saved on the seat with who and when; the thread gets "🧾 <@member> set the PF <role> to Name@World."
- Organizers can do the same from the party edit screen (builder's call where it fits).
- The FFLogs check uses whatever is stored when the search runs; a change after a sure result doesn't re-run it.

### `/fflogs test` (new `bot/fflogs_test.py`, registered in `commands.py`)

- Opens a private menu:
  - fight (fights with an FFLogs block only);
  - your character (default: main);
  - up to 7 Discord members (user select), each with their character (default: main; a member without a linked
    character can still be added and simply has none);
  - PF players as `Name Surname@World`, checked on the Lodestone;
  - **What to test** (optional, shown on the result): normal / "I'm playing a different character than the one I
    picked" / "a member with no linked character" / "a PF player typed by hand" / "logs uploaded late".
- **▶ Starting now** creates the party in the server's hidden test event (made on first use, `is_test = 1`,
  status `open`) with a slot starting now and its "We started" time set. **🏁 We're done** records the end and
  queues the search exactly like `enqueue_party_end` (same delay and retries).
- Result: posted as a follow-up in the channel the command ran in, mentioning the tester (ephemeral messages
  can't be sent hours later), with the usual ✅/❌ buttons, plus one line per expected player found / not found
  and the scenario. A copy goes to the organizers' channel marked "🧪 Test".
- Limits: one open test per player; a test not ended within 4 hours ends itself.
- `FFLOGS` disabled or the fight has no FFLogs data → the command says so and does nothing.

## Constraints

- Schema only through a new migration; additive.
- All SQL in `bot/db.py`. No heavy loops in interaction handlers (Lodestone check is one request; FFLogs work stays
  in the queue).
- FFLogs budget guard unchanged; the extra report-players call is 1 point per report tried.
- Player-facing text in Emi's tone; times per the ET-first rules (ET, then the reader's time).
- Never one server's channels/roles in another.

## Left to the builder

- Exact placement of the 🧾 button and the organizer-side PF character edit.
- How `prog_jobs` carries a PF candidate (separate column vs. not queuing PF candidates as their own job and
  trying them inside the party search, which already loops over candidates; the latter is preferred).
- Test event naming ("🧪 FFLogs tests") and how its slot keys are formed.

## Calls I made (for Emi to check)

- Thresholds 6 (sure) / 4 (minimum), in config.
- PF characters' prog isn't stored.
- Test results go to the channel the command ran in plus a 🧪 copy for organizers.
- One open test per player; auto-end after 4 hours.
- A party checked before this change keeps the old trust behaviour.
- A test's members are scored against the found report like a real party, so their reached prog can rise from a
  test (it's real play). Tests never give trust credit (the test event is left out of trust).
- Anyone can run `/fflogs test`; added members are mentioned in the result, nothing else is sent to them.
