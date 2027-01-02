# Running an event

The organizer and player side of the bot: a run from creation to party threads. Setup is in the [README](../README.md).

## A run, start to finish

A run spans several days, but **each day has its own signup cutoff** (a fixed clock time, the day before by
default) and its own export, solve and import. Players cannot plan a whole week and their prog changes daily.
At each cutoff the bot can run the solver itself (see [Running the solver](#running-the-solver)); otherwise it nags the
  organizers until `/draft export` is run.

**Times.** Every time people plan around (a slot or party start, a closing time, an opening time) reads in New York
time first, 12-hour, labelled ET ("Mon 28 Dec, 8:00 PM ET"), so players and organizers in different timezones can name
the same time to each other. Then comes the reader's own time: in message text a Discord timestamp ("your time: …",
shown in each reader's clock, also in shared posts); in dropdowns and form text, where Discord timestamps don't
render, "· yours Tue 1:00 AM" from the reader's saved timezone (`/availability timezone:`, else the server's), left
out for New York. Tables (the `/run status` heatmap, the grid card, the hub's slot list) keep one ET column and say
once how the reader's clock differs ("your time is ET +5h"). Shared labels (thread names, the public live grid) are ET
only. Times that are only about now (party started, ends automatically, undo until, "closes in 2 hours") stay plain
Discord timestamps. In `/run create`, party times are typed in ET; closing and opening times are typed on the
organizer's own clock and shown back as ET with theirs. Both `/run create` and `/run edit` have a **🕒 Your
timezone** button: the players' picker in place of the screen (or ← Back), and the screen redraws in the new time;
in `/run create` a closing timezone still at its default follows it, one typed in step 3 stays.

| Step | Who | What |
| --- | --- | --- |
| 1 | organizer | `/run create` opens a private **guided form**: a numbered checklist that ticks each step once it is set and shows what it holds (steps left alone keep their defaults, marked "(default)"), with the next step's button highlighted. **1 Basics** (name, type, fight, dates; dates as YYYY-MM-DD), then the day menus appear: untick days of the range, or change one day's party times or closing time. **2 Times** (first and last party start in ET, the hint giving 20:00 ET on your clock; party length), **3 Signups close** (closing time, how many days before, timezone: defaults to your own timezone, empty means ET, and the closing and opening times you type are read in it, a day's own closing time too; not shown for availability events), **4 When & where it opens** (channel for the sign-up post, role to ping, message on the post, when to open by itself; left empty, the event stays hidden from players until you open it with `/run edit`). Under the checklist, one line per day (party times and when signups close), or the problems to fix, each naming the form field and its spec key. Nothing is saved until **Create event**, which stays disabled while there are problems. `/run create` with a JSON file attached does the same from an [event spec](event-spec.md); `/run spec` sends an existing event's spec back as a file. The result is a draft run with its slot grid and one cutoff per day (default: `cutoff_time` (`23:59`) `cutoff_days_before` (`1`) days earlier, so Monday closes Sunday 23:59). A day already past its cutoff when the run opens starts closed. Creating is refused if a cutoff is not before that day's first slot. When the event has an announce channel the bot posts a card there: the role ping, the organizer's message, one field per day, and the buttons **📅 Sign up** (straight into this event's signup, no picker) and **🗓 My schedule**. The card is edited, never reposted, whenever it changes: each day shows when it closes, then closed, parties posted or cancelled; the title says signups open, signups closed, finished or cancelled; Sign up goes once no day takes signups and both buttons go once the event is over. |
| 2 | organizer | `/helper`: the helpers hub: who helps with which fight, the helper role and players who need company (see below). |
| 3 | organizer | `/run edit` opens a private **panel** for an event (a picker first when several are live): pick a day, then **Open event** / **Close event** / **Reopen event**, **Close this day now** / **Reopen this day**, **Change closing time** (also reopens a closed day or event; it becomes the day's planned closing time; the time is typed as YYYY-MM-DD HH:MM and read in your own timezone unless you type another, and a timezone that isn't real is refused) and **Change days** (add dates or ranges, which copy the first day's party times and get the usual closing time; remove days, refused for a day that was exported or has parties; removed days drop their signups), **Edit details** (name, and the group size of an availability event) and **Cancel event** (asks first): every day that hasn't started is cancelled, days already played stay as they are. For `cancel_undo_minutes` (15; less if a cancelled party starts sooner) the toggle reads **Undo cancel**; after that each party on a cancelled day that hasn't ended gets a note in its thread (they can still play and still press Help, but an organizer might not be around). Cancelled days can't be exported, imported or approved and get no reminders. Deleting an event for good is `/debug delete_event` only. `/run status` ends with the event's recent changes (who closed, reopened, cancelled, … and when). Closing the event or a day asks first and keeps each day's planned cutoff: **Reopen event** gives every day still before its planned cutoff (and not exported) its signups back, **Reopen this day** does it for one day closed early. Once its last slot has ended the event is *finished*: it can't reopen and leaves the pickers. Several events can be open at once. |
| 4 | players | `/availability`: pick roles (the **Roles** button turns the menu into one toggle button per role: green is on, every click is saved at once, **← Back** returns; until you pick some the menu shows a red warning and the player is not placed in any party), prog checkpoint (shown prominently, since it changes), then a day and its slots. Each day shows when it closes and how many of its slots are ticked; a closed day is read-only. Until any slot is ticked the menu opens with a warning that the player won't be placed (both event kinds; an empty signup is not a signup), and an open day with nothing ticked shows "Tick every slot you can make on <day> · ET" (plus "your time (<zone>) under each" for players off New York time) in the slots list. The **⚙ Limits** button (green like Roles, showing the per-day limit, "⚙ Limits: 2/day"; grey and disabled until a prog checkpoint is picked) sets max per day, max per run and how many checkpoints lower they accept (the form preselects the lowest checkpoint until the player has saved limits for that event, then their saved choice; nobody plays lower without submitting the form or `/limits`). `/limits` and `/myschedule` show the same. Roles, prog and limits stay editable while any day is open. Prog is kept per fight (a checkpoint picked in a UWU event is not the player's prog in an M9S one); limits are per event; roles are shared. **Timezones:** `/availability timezone:` (autocomplete, e.g. Europe/London) saves the player's own timezone. The slot dropdown names every slot in New York time, labelled ET and 12-hour ("8:00 PM ET"), so players can name the same slot to each other, with the player's own time on the grey line under it ("your time: Tue 1:00 AM", with the weekday when it falls on another day there; left out for players on New York time); each day's "closes" line does the same. Days stay New York days. Without one, the server's `/settings set timezone` applies, else New York; the menu says which. A player without a timezone is asked for it before their first signup ("which of these matches your clock right now?", each choice a name people use, like "Pacific (US)" or "UK & Ireland", with its time now and the real zone name under it, or **Keep** the server's); any answer counts, so they are asked once (`ask_timezone_first`, on by default). The signup view has a **🕒 Timezone** button; changing it never moves ticks (they are fixed slots), it redraws the signup in the new times and lists the ticks on days still open so the player can check they are the times they meant. |
| 5 | organizer | `/run status [day]`: each day's state (open, closed, exported) and cutoff, plus ticks per slot split into the seven roles (MT, OT, RG, SH, ML, RN, CS) with a marker where the role mix could fill a party. For an availability event (see below) `/run status` is the **grid card** instead. |

**Availability events** (`"mode": "availability"`, or "Availability only" in the guided form) are the bare
event system, for a rough idea of when people are free: players tick slots and nothing else. There are no cutoffs
(each slot can be ticked until it starts; started slots leave the menu but their ticks stay), no snapshots, no
export, solver or parties. The `/run edit` panel has Open/Close/Reopen event, Change days, Edit details (name, group
size), Cancel event and **Live grid**.

* **Grid card** (`bot/grid_card.py`): one column per day, each slot with how many people ticked it, colored against
  the group size: 🟩 a full group, 🟨 half or more, 🟥 fewer, ⬛ nobody. **Best** names the three slots with the most
  people; started slots are struck through but keep their count. `/run status` shows it privately in ET with how the organizer's
  clock differs, with a day picker under it that names who is free in each slot (`/run status day:` keeps the old
  text with names). A card too long for Discord drops its last days and says how many.
* **Live grid**: the panel button asks for a channel (of this server), posts the card there in ET
  and the minute loop edits it whenever it changed. **Stop live grid** deletes it. After the event finishes, or is
  cancelled for good, it gets one last update and stops. A deleted message just stops the updates; a missing
  permission is retried like other Discord actions.
| 6 | bot | At a day's cutoff the bot posts in `reminder_channel_id` (pinging `organizer_role_id` if set) and repeats every `reminder_interval_minutes` (30) until that day is exported or its first slot has started. State is kept in the database, so a restart neither repeats nor forgets. With no channel configured the bot logs a warning and `/run create` says so. |
| 7 | organizer | `/draft export [day]`: the earliest closed day that is not exported yet. An open day is refused unless `force:true` (a forced early export does not stop the reminders). The bot attaches `<run>-<day>-signups.json` and saves it in `exports/`. The reply lists every player prog trust seats below their claim, with the reason (`Trust: …`, see [feedback-and-scoring.md](feedback-and-scoring.md#prog-trust-where-the-solver-may-seat-a-player)); `/trust` shows or overrides a player's trust per fight. `/run close [day]` closes a day now (no day: every remaining day) and `/run extend day new_cutoff` moves a cutoff. An open event closes by itself once its last slot has ended (the same as **Close event**), so it stops showing in pickers and its players are no longer rechecked on FFLogs; until then it stays open while its parties play. The bot says so in the reminder channel (not for one that ended more than a day ago, e.g. events left open from before this existed) and in the event's log. |
| 8 | whoever runs the solver | `python ../raid-solver/solve.py exports/<file>.json -o draft.json` (the solver reads `ready_prog` / `max_prog` from `scores`). |
| 9 | organizer | `/draft import [day]` with `draft.json`. Without `day` the bot finds the day by matching the draft's fingerprint to each day's signups (exported days first; a forced early export works too), and asks for `day` when several days were exported and none matches. Confirmation messages already posted for that day are updated to the new parties. It replaces only that day's draft and refuses a stale file or a slot on another day. Nothing is posted to players yet. |
| 10 | organizer | `/draft approve [day]` marks that day's draft parties `confirmed` and posts them in `parties_channel_id`: one public thread per party (`<event> · <day> <time> · Party <n>`), holding its message (the party's time as a Discord timestamp and its target checkpoint; the member list, with roles and helper / "placed below their prog" marks, is in the confirmation message in the same thread). Refused if the day has no draft or is already approved. With no channel configured (or one the bot cannot find) the day is still confirmed and you are told, and players see their party under `/myschedule`. If some posts fail, running it again posts only what is missing. A confirmed day can no longer be replaced by an import. |
| 11 | players | When a slot ends, the bot (in its once-a-minute loop) posts once in each party's thread its "Rate party N" button ("This slot has ended. Please share your feedback on the party's quality…"); a party ended early with its button gets it at once. See [Expectation reports](feedback-and-scoring.md#expectation-reports-did-anyone-hold-the-party-back). |
| 12 | bot | `thread_cleanup_days` (default 2, per server with `/settings set thread_cleanup_days`, 0 = never) after a party ended (its **Party ended** button, else its slot's end) the bot deletes the party's thread. Ratings close at the same moment. Threads from before per-party threads (one per slot) go once every party of the slot is that old. Without **Manage Threads** the delete waits on the permission (see "Missing permissions" below). |

### Running the solver

The solver uses the computer the bot runs on, so the bot's **host** decides, not a server's organizers: the bot's owner
on Discord, or `SOLVER_USER_ID`. `/solver` (host only, bot-wide) shows and sets it:

* **Request** (default): when a day's signups close the host gets a DM with **▶ Run now**, **⏰ Later** (1, 3 or 6 hours,
  or only when they press Run; never past the first slot) and **✋ Don't run**. No answer within `wait` minutes (60,
  but at the latest an hour before the first slot): it runs.
* **Auto**: it runs as soon as the day closes. **Manual**: it never starts by itself (steps 6 to 9 by hand).

A run does steps 7 to 9: export, `solve.py` in a separate low-priority process (one day at a time, stopped after
`solver_timeout_seconds`), import. The result is a **draft**: step 10 stays with the organizers. The host gets a DM with
who has no party and why; the reminder channel gets "Draft ready", both with the buttons below, repeated every `reminder_interval_minutes` until the
day is approved or starts. The export reminder keeps quiet while a day has a start time.

The day goes back to the organizers (the export reminder returns) when the DM can't be delivered, the host says no, the
solver fails or takes too long, or signups changed meanwhile. A day with a draft, approved parties or an export is never
touched. A start time that passed while the computer was off, and a run a restart cut short, are asked about again.
State is in `solver_requests` and `solver_settings` (migration 0039), code in `bot/solver_run.py`.

**Who is missing** (`bot/shortage.py`): `shortage_hours` (6, in `config.json`; 0 = never) before a day closes the
reminder channel gets one message with the fewest people that would fill one more party, per time: "a main tank (P1
Plumes) or a regen healer (P2 Fresh)". The checkpoint is where that person would play. `missing.py` in the solver's folder
works it out from the signups so far; it only counts seats, so required support needs are not looked at. No message when
more than three people are missing, and none while `/solver` is on **Manual**. Once per day (`run_days.shortage_utc`,
migration 0042).

**Looking at a draft** (`bot/draft_view.py`): **👀 See the draft** (or `/draft view [day]`, also for an imported draft)
opens a private screen with every party's target, members and their prog, who has no party, and the times that didn't
fill. **✅ Approve** asks first, then does what `/draft approve` does; it refuses if the draft changed after it asked.
**Almost full:** the solver also suggests parties that lack one or two players, from whoever is still free. The screen
lists them below the draft; the dropdown **➕ Add an almost-full party to the draft** adds the picked ones. Nobody is
told before **Approve**; the party's thread then says which seat is open ("Short by 1: still needs a caster"), to fill
with the slot editor (a player, or Party Finder). Stored in `draft_almost_full` (migration 0040).
**📎 Files** sends the whole draft as `draft.txt` (Discord previews it: easier than pages when there are many parties), and the
draft and the signups as JSON, to edit by hand and `/draft import` again. They are built from the
database, not from `exports/`, and word the reasons without the solver's own text. Organizers of that server can use the
buttons, and the host (also in the DM).

**Why a player has no party:** `/myschedule` says it in one line once the day is approved ("No party this time: not
enough healers at your times."). The solver sends the reason as data (`unmatched_players[].why`), the bot words it
(`bot/no_party.py`). The solver's own text (`reason`) can mention dislikes, which are confidential: never show that one
to players.

Carry-over between days is done by the bot, so the solver is unchanged: each player's `max_per_run` is reduced
by the parties they already have on earlier days of the same run (players with none left are left out of that
day's export with a warning), and "unmatched last time" looks at the previous day that has approved parties,
falling back to the previous run. Only **confirmed** parties count: if an earlier day still has an unapproved
draft, the export says its parties are not counted (and which `/draft approve` to run).

### Several events at once

A server can have any number of open events. `/availability`, `/limits` and the panel button ask the player which
event they mean when more than one is open (with one open event nothing changes); `/myschedule` shows one card per
open or closed event (up to 10; more are named underneath): its phase, the player's roles, prog, limits and warnings,
then one block per day they ticked or play, with that day's state (closes in …, a draft is with the organizers, parties
posted, closed, cancelled), their party first (time, role, character, thread) and their ticked slots on one line. A
cancelled event stays listed for a player who still has a party in it. An announcement's My schedule button shows only
that event. Organizer commands use the newest event by default, but when
more than one event is live (draft, open or closed and not finished) they ask
for the `name` option instead of guessing. A player who ticks overlapping slots in two events gets a "Double-booked"
warning in their availability view and `/myschedule`; nothing stops them, since the bot cannot know which one they
will play. One prog point per player is still shared by all events (per-fight prog is not built yet).

### Confirmations and the status dashboard

* **Before approval:** `/draft confirm [day]` posts one message per slot in the parties channel, pinging that slot's
  draft members, with **I'll be there** and **Can't make it** buttons. The message is edited as answers come in
  (✅ confirmed, ⏳ waiting, ❌ can't make it). Running it again pings only the people who have not answered and
  replaces the old message.
* **A DM after confirming:** the first time a player presses **I'll be there** for a slot, the bot DMs them their
  party number, role, the time (local to them) and, once the parties are approved, a link to their party's thread.
  Before approval there is no thread yet, so the DM says so. Pressing the button again does not DM again, and a
  player with closed DMs is told so in the reply (they stay confirmed). Switch it off with `dm_on_confirm: false`.
* **Can't make it** asks for a reason, **unavailable at this slot** by default: it unticks that slot so the next
  `/draft export` leaves the player out of it. Other reasons: *unavailable the whole day* (unticks the day), *don't
  want this role or party* (ticks are kept; the organizers are told) and *other* (free text; unticks the slot). The
  bot says in the channel what happened, pinging the organizer role. To fix the party the organizer re-exports, runs
  the solver and runs `/draft import` as usual.
* **Confirmations live per slot and player, not per party**, so a new draft keeps them for everyone still seated in
  the same slot. A new import forgets declines and the rows of players who are no longer seated.
* **After approval:** each party's thread gets the same message, listing only that party, for its members who have
  not confirmed (nobody is pinged if all did). `confirm_reminder_hours` (default 3) before the slot, the minute loop pings the still-unconfirmed
  once more. A decline in the thread tells the organizers to swap the player out with **Edit composition**; a
  player swapped in is asked to confirm too.
* **`/party dashboard [day]`** (organizers, private): a day picker, an "only needing attention" filter and a party
  picker with a detail page (members and their confirmation, an **Open thread** link, **Nudge who hasn't answered**).
  A party needs attention when: a draft has a declined player; an approved party has a declined player, is not
  posted in a thread, has a thread the bot cannot open, has not-confirmed players within the reminder window, or
  has fewer than the full party. 🔴 urgent (approved party), 🟠 needs a decision, 🟡 informational.
* The solver is unchanged and knows nothing about confirmations, so a re-run may move someone who had confirmed.
  Their confirmation stays valid only if they land in the same slot.

### Helpers and pairing a player with them

`/helper` opens the private **helpers hub**: everyone who helps and with which fights, and the players who need support.
Helping is per fight and per server, never for all fights at once.

* **➕ Add helpers:** pick players and the fights they help with. **Pick a helper** opens their page to change those
  fights or remove them. ⚠ marks a helper with no roles or prog for a fight: exports leave them out until they set both
  in `/availability`.
* **🆘 Needs support:** players of a fight who should be seated with helpers (see below).
* **⚙ Helper role:** everyone holding that Discord role counts as a helper for the fight; this needs
  `MEMBERS_INTENT=1`, see the README's Settings.

Helpers fill gaps: when seats are scarce the solver seats progging players first.

**Pairs.** `/run hub` → **🔗 Pairs** names two signed-up players who should be in one party (`player_pairs`, per event;
exported as `pairs`). A pair counts on every day both signed up for, or only on the days picked. ⚠ tells what stands in
the way: no time in common, only the same role, prog too far apart. The solver tries hard but never drops a party for a
pair. Pairs are not snapshotted, so they can be made until the solver runs; after that, `/draft export` and solve again.
**Clear all pairs** removes them all at once.
The draft shows "🔗 with …" and lists the pairs that couldn't be seated together. It never says why, because the solver
also ignores a pair when either disliked the other, and dislikes are confidential.

There is no skill rating yet, so "good player" is inferred: a helper, or anyone whose prog is above the flagged
player's (and who does not need support themselves). A flagged player is seated, by the solver, with that many of them
(1-4 in the form). *Preferred* is a soft rule (the solver tries its best); *Required* is hard (the player is left out
when it cannot be met). It is stored per fight and server (`server_support_needs`, `server_helper_grants`, `helper_roles`) and exported as `players[].needs_support`
and the helper flag, so the solver needs its matching `needs_support` support (see its README). Like helper grants,
none of it is snapshotted: change it, export again. The solver's `max_helpers_per_party` still applies, so needs above
it are met with higher-prog players.

## Snapshots: a day's signups are frozen at its cutoff

Roles, prog and limits belong to the player, not to a day. Without a snapshot, a player editing their profile
for Wednesday after Monday's cutoff would change Monday's export and Monday's draft would be refused as stale.
So at each day's cutoff the bot saves a **snapshot** (`day_snapshots`) of every player who ticked a slot that
day: display name, roles, prog and their effective limits (defaults included).

* The once-a-minute loop takes due snapshots (cutoff passed, none yet), also when no reminder channel is set.
  closing a day or the event in `/run edit` takes the snapshot of each day it closes. A day nobody signed up for still gets the marker
  (`run_days.snapshot_utc`), so taking it again is a no-op. A snapshot is never overwritten.
* `/draft export`, `/draft import` and `/run status` take a missing snapshot of a closed day on the spot. It is
  flagged **late** (so is one the loop took more than 5 minutes after the cutoff, for example after downtime),
  and the export then warns: "Snapshot taken late: profile edits between the cutoff and now may be included."
* A day's export and import read its snapshot for name, roles, prog and limits; ticks stay live (they cannot
  change after the cutoff). The remaining per-run cap is the snapshot's `max_per_run` minus the parties the
  player has on earlier days at export time. A forced export of a still-open day has no snapshot and uses live
  data, and the whole-run export without `day` stays live.
* Changing a day's cutoff in `/run edit` drops its snapshot (the day reopens); a new one is taken at the new cutoff, and an
  earlier export of that day is stale by then.
* **Helper grants are not snapshotted.** Organizers grant helpers on purpose, so a `/helper grant` or `revoke`
  after the cutoff still changes the export and makes an older draft stale.
* Players see a line after changing roles, prog or limits when a day they signed up for is already frozen
  ("... saved at their cutoffs. This change applies from <first open day>."), and `/myschedule` lists the prog
  locked in for each such day. Days exported before this feature existed have no snapshot and stay live.

## Party threads: ending, editing and swapping

Each approved party gets its own public thread, whose first message has buttons that keep working after a restart.
Parties approved before per-party threads existed keep their shared slot thread.

* **Party ended** (any member, or an organizer): refused before the slot starts, asks for confirmation, then marks
  the party done, logs the minutes played for burnout tracking and posts the rating button. An organizer can end it
  for everyone or undo an ended party (not an automatic end: it would end again at once; 🏁 records a later end).
  When a party's time runs out, the minute loop ends it automatically. FFLogs results go to the organizers' channel
  with the log links and the thread (see `feedback-and-scoring.md`).
* **🎮 We started** (any member, or an organizer; once): press when the lockout really starts, from 30 minutes before
  the slot until its end. The party then ends automatically the slot's length after that moment, even past the
  slot's scheduled end; ratings and thread cleanup follow that end. The thread is told when it will end.
* **🏁 Ended now** (any member or an organizer; once): shows after an automatic end, and the thread is told about
  it. Press it when the party actually stops, within 1 hour of the automatic end. It fixes the play time (real start
  to real end) and widens the FFLogs search to the real end.
* **Stored times:** a party keeps its natural end (`scheduled_end_utc`, the slot's end), its automatic or button end
  (`ended_utc`, `ended_by`), its real start (`started_utc`) and its real end (`finished_utc`). The FFLogs lookup
  searches from the real start (else the slot's start) to the real end (else the end) ± `prog_window_margin_minutes`.
* **/run hub** (organizers): one private panel per event. Pick a day and a slot; the overview shows each day's
  state and cutoff, every slot with who ticked (role counts, how many full parties the role mix could make),
  approved and draft parties, and the next step. **Who signed up** lists the slot's players (as Discord mentions, so each shows the person's current
  name and opens their profile; the panel is private, so nobody is pinged) by prog point (by name, without its
  number) with roles (the bot application's emojis `MT`, `OT`, `REGEN`, `SHIELD`, `MELEE`, `PRANGE`, `CASTER`, loaded
  at start; a missing one falls back to text). A long list moves into embeds and is cut into pages (◀ / ▶,
  about 30 players a page with emojis), and a **role filter** (row 4) shows only who can play one role,
  helper (⭐) and support-need (🆘) marks, flags players missing roles or prog, and compares each selection with the
  FFLogs prog map: `✅ FFLogs` (FFLogs shows the selected checkpoint or further), `⚠ FFLogs N below` (FFLogs shows N
  checkpoints less), `⏳ FFLogs check queued`, `FFLogs: no logs` (scanned, nothing of this fight), `FFLogs: not
  checked` (a character, but no finished scan) or `no character`. The
  overview counts the FFLogs checks still queued for the event's players. Buttons open **Edit parties**
  (the slot editor, even when the slot has no party), **Dashboard**, **Helpers** and **Edit event**.
* **The slot editor** (Edit parties / Edit composition) shows each party's members with their role emoji, prog point by
  name and the same FFLogs mark as the hub, and the standby pool best prog first. Its dropdowns carry the seat's role
  emoji and a second line with prog, roles and FFLogs. Swapping or adding lists the players who can play the open seat
  first ("can play Regen healer"), clean candidates before those with a warning; a candidate's second line tags
  the same problems Stage would warn about (`⚠ below target`, `didn't tick`, `in this slot`, `day max`, `run max`).
  **Fill from standby** stages an Add for every open seat of the picked short party (or of every short party). The
  seat with the fewest candidates goes first, so a flexible player is not used up on a seat others could take. Each
  seat gets a standby player who can play its role, ranked: no warnings; then, while the party has an unmet
  *required* support need, someone who counts as support (a helper, or prog above the supported player's); then at or
  above the party's target; then fewer parties this event; then prog closest to the target (high-prog players stay
  free). Seats nobody can fill are listed. Nothing changes until Apply; **Clear staged** drops every staged change
  (Undo last drops one). A list longer than a dropdown holds ends with *More… (page 1/2)*. Members without a
  verified character are counted in one line instead of tagged one by one. It opens on *Add a player* only when a
  party is short, else on *Swap*. A text too long for one message moves into embeds. Every pick names prog points
  (`P2 Nails`), never their numbers.
* **Change notices**: a player taken out of a party is DMed first (with the *Why was I swapped?* button); if their DMs are closed the notice goes to the parties channel instead, and the organizer is told which players that happened to.
* **Request help**: every party message has a 🚩 *Request help* button (players in the party and organizers). It asks for
  an optional note and who should see it. **The party and the organizers** (default) flags the party (🚩 line on the
  party message, a line in `/run hub`, an urgent issue on the dashboard), says so in the thread (pinging the fight's
  helper role if one is set) and posts the request in the organizers' reminder channel, pinging the organizer role,
  with a link to the thread. **Only the organizers (private)** posts only that reminder-channel message (marked
  private); nothing shows in the thread. It needs the reminder channel to be hidden from `@everyone`: if everyone
  can read it the request is refused and the player is asked to message an organizer (`/settings set` warns). Without a reminder channel a public request pings the organizer role in the
  thread as before, and a private one tells the player to contact an organizer. Pressing it again (now *Help
  received*) clears the flag. In the slot editor, **Role…** chooses the role a player
  sits for the next swap or add (automatic by default).
* **Helpers in parties**: the slot editor marks seated helpers (⭐) and players who need support (🆘 and the number),
  and the hub and editor warn when a player who needs support has fewer helpers or higher-prog players in their
  party than flagged (a warning for required needs, a note for preferred ones). `/helper` warns about granted
  helpers who lack the helper role and counts role holders who were not granted by hand.
* **Manual parties**: in the slot editor, **New party…** creates an empty approved party in any slot (it gets its own
  thread) and **Delete a party** removes any approved party: an empty one at once, one with players after you give a reason (they are taken out with the usual notice, and the notice's button keeps working after the party is gone); its thread is deleted with it. Fill a new party with *Add a player*.
  **Filter players…** narrows the pickers by role, prog range and party (the party filter applies to the lists of seated players), and can list everyone who signed up for the event
  instead of only who ticked the slot.
* **Edit composition** (organizers): opens a slot editor showing every party of the slot and the standby list.
  Pick an action, the player and the target, press **Stage**; nothing changes until **Apply**. Actions: swap a
  player for another, change a role, move a player to another party of the slot (it needs a free seat; use trade
  when both are full), trade two players between parties, take a player out (the party is left short and flagged),
  add a player to a short party, and add or remove a **Party Finder** seat. **Undo** drops the last staged edit.
  Swaps and removals need a reason (did not show up, can't make it, role or prog did not fit, other). Replacements
  come from the standby list, but any Discord member can be chosen. The editor warns when the replacement has not
  signed up, does not list the role, has a prog below the party's target, did not tick the slot, is in another
  party of that slot, or would go over their daily or per-run limit; **Apply anyway** forces it. Errors (a full
  party, the same player seated twice) always block. Everything staged is applied in one transaction, with one
  message in each party thread that changed (a move shows in both parties; players are added to and removed from
  the threads) and one parties-channel notice per player who left the slot, who also gets a **Why was I
  swapped?** button. Players moved inside the slot are not told they left. Players who join are asked to confirm.
  The old export JSON and `/party import` go through the same code (`bot/party_edit.py`).
* **Short parties and Party Finder**: a party with fewer than 8 seats is flagged (`⚠ Short by N`) in the
  confirmation prompt and the status dashboard. Party Finder players are not Discord members, so they are stored as
  seats (`party_pf`: role, optional name, who added them) that count as filled and show in the prompt and dashboard.
  Once a seat exists, anyone in the party can name the PF player's character with **🧾 PF player** on the party
  message (checked on the Lodestone; leave the name empty to clear it; a party member's own character is refused), so the FFLogs check can find the log through them and count them; see
  [feedback-and-scoring.md](feedback-and-scoring.md). Players can test the FFLogs check on any group with
  **`/fflogs test`** when `FFLOGS_TEST_COMMAND=1` (off by default).
* Edits are allowed until the slot closes. `/draft approve` stores the parties exactly as the solver made them
  (`party_originals`) and every later change goes into `party_changes`, so manual edits can be compared with the
  solver's output later (the aim is that most changes end up being just no-shows).

### Testing party threads (`DEBUG_COMMANDS=1`)

* **`/debug parties member day [count] [role] [time] [target] [name]`**: `count` approved parties on that day, one per
  slot from `time` on (a player sits in one party per slot), each with `member` as `role` (default: their first role)
  and seven seed test players who are already confirmed, so only the member is asked. They are posted in their own
  threads like an approved draft. `uv run python -m bot.seed --remove` deletes the test players later.
* **`/debug clear_day day [name]`**: deletes every party of the day (drafts too), their threads (old slot threads
  too), confirmations and draft confirmation messages, so the day can be imported or made again.
* **`/debug complete [day]`** ends the day's slots now (ratings open); **`/debug cleanup [day] [name]`** then deletes
  the threads of ended parties at once instead of after `thread_cleanup_days`.

## Characters

Players link verified FFXIV characters (alts allowed, up to 8): `/character add` gives a one-time code to put in
the Lodestone profile, `/character verify` reads the profile and finishes the link, `/character list` and
`/character remove` manage them. The Lodestone id is the identity, so a rename or world transfer does not break the
link. After verification the bot looks the character up on FFLogs and keeps name and world current. A player with
several characters picks which one they bring for each day when signing up, and the choice is frozen in that day's
snapshot. Lodestone has no API, so this reads the public pages and is the fragile part (`bot/lodestone.py`); the
region is `lodestone_region` in `config.json`.

## Missing permissions

When Discord refuses something because the bot is missing a permission, the bot does not give up. It stores the
action and tries again every `retry_minutes` (10) for up to `retry_days` (7), so fixing the permission is enough:
nothing has to be redone by hand and the bot does not need a restart.

- **What is retried:** posting the parties of an approved day (threads, party messages, confirmation requests), the
  opening announcement and its later edits, confirmation requests, party message updates, rate buttons, thread
  member changes and change notes from the slot editor, deleting old party threads, the player panel, notes for the organizers (an event that closed by itself), and cancel notes in party threads.
- **What organizers see:** the first refusal in a channel posts one message in the reminder channel naming the
  channel, what failed, and the permission it needs. When everything waiting in that channel worked, a ✅ message
  says so. `/settings show` counts what is waiting.
- **When the organizers' channel itself is unusable** (the bot cannot see it or post there, or none is set while
  something waits), the warnings cannot be posted. Instead, `/settings show` names the missing permission and the
  organizer-only replies of `/run hub`, `/draft approve` and `/settings retry` carry a ⚠ line saying the warnings
  don't reach them. Nobody is sent a DM.
- **A server the bot is not in** (it was removed, or a test database holds another server's events): its events stay
  in the database and database-only work goes on (finished events still close), but the minute loop tries nothing
  in Discord there and nothing is queued for retry. The log says it once per start: "Not in server …: skipping its
  Discord updates". Retries already waiting for that server stay stored and run again if the bot is added back within
  `retry_days` of the first refusal; older ones are dropped then. FFLogs lookups for its parties still run, but
  their notes in party threads are not posted.
  Until the bot has its server list (right after starting) every server counts as joined.
- **`/settings retry`** tries everything of the server right away (after fixing a permission) and lists what is done
  and what still fails.
- **What is dropped instead:** an action whose party, thread or event is gone, whose rating window closed, or whose
  slot already ended (confirmation requests, change notes) is dropped quietly. Other Discord errors (outages) are not
  stored: the reminder loops already retry those, and `/draft approve` can be run again.

