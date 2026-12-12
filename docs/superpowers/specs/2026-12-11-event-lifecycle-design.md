# Event lifecycle: announcement buttons, a self-updating card, close/reopen, finish, cancel, an action log

## Why

Organizers and players follow events in Discord. Today:
- the announcement is a static card that says "use /availability";
- closing an event or a day is a single click that cannot be undone, because the cutoffs are overwritten;
- an event never ends on its own (`status` stays `open` forever until someone closes it);
- the only way to get rid of an event is Delete, which is meant for debugging and erases parties and ratings that scoring still uses.

The goal is that the announcement is the place players act from and always tells the truth. Organizer mistakes
(an accidental close or cancel) can be taken back. Events end by themselves, and history is kept.

## Goals

1. **Announcement buttons.** The announcement gets **📅 Sign up** and **🗓 My schedule**, bound to that event. Sign up opens
   the same view as `/availability`, already on this event (no event picker).
2. **A self-updating card.** The card is rebuilt from the database whenever something it shows changes:
   - each day's field: open with its cutoff, closed, cancelled, or "parties posted";
   - the title: open / signups closed / finished / cancelled;
   - the buttons: Sign up only while some day takes signups, My schedule until the event is over, none once it is over.
3. **Close with confirmation, and Reopen.** **Close event** and **Close this day** ask first.
   - A closed event shows **Reopen event**; a day closed early shows **Reopen day**.
   - Reopen restores the planned cutoff of every day that hasn't passed it and wasn't exported. Days past their planned cutoff stay closed; Change cutoff remains for those.
4. **Finished.** An open event closes by itself once its last slot has ended (the auto-close already built on this
   branch). An event that is closed and whose last slot has ended is *finished*. Finished events cannot be reopened,
   leave the pickers, and stay as history. When the bot closes an event by itself, it posts a one-line note in the
   reminder channel.
5. **Cancel replaces Delete.**
   - **Cancel event** (asks first) cancels every day that hasn't started; days already played stay as they are.
   - For a short while it can be undone (**Undo cancel**).
   - When that window ends, each approved party on a cancelled day gets a notice in its thread: the event was cancelled, they can still play, and they can still ask for help, but may not get it.
   - Delete moves to `/debug` only.
6. **Action log.** Every organizer and bot action on an event is recorded with who and when. `/run status` shows the last
   few.
7. **Failures go through the retry system.** Every Discord action here can hit missing permissions:
   - editing the card;
   - posting the reminder-channel note;
   - posting the cancel notices.

   Each one uses `bot/retries.py`, like the announcement and party posts do today.
8. **`/myschedule` as cards.** One embed per event (the announcement's colour, at most 10 per reply; beyond that, a
   "+N more: names" line instead of truncating mid-text):
   - the title is the event name and its phase word (signups open, signups closed, finished, cancelled);
   - a "You:" line with roles, prog and limits (none for availability-only events), and double-booking warnings;
   - one block per day: its state (closes in …, closed, a draft is with the organizers, parties posted, cancelled), then the player's party with its time, role, character and a thread link, then their ticked slots on one line.

   Times are Discord timestamps. Which events are listed follows the Phases section. The announcement's My schedule button shows only that event's card.
9. **Timezone, asked once and always at hand.**
   - The first time a player without a saved timezone starts a signup (announcement button, panel button or `/availability`), the bot first shows the existing timezone picker (each option shows its time right now): "Before you sign up: which of these matches your clock right now?" It adds **Keep <server timezone>**. Any answer is recorded, so it is asked once, and the player goes straight on to that event's availability view.
   - The availability view gets a **🕒 Timezone** button.
   - Changing the timezone never moves ticks, because ticks are fixed slots and the timezone only changes labels. When the player has ticks on days still open, the reply lists them in the new time ("Still the times you meant? If not, fix them below."), and the availability view is redrawn with the new labels.

## Non-goals

- A "Remind me" button (DM before a cutoff), a "Notify me" ping-role button, an "Organized by" line, and Archive.
  Archive is no longer needed: finished and cancelled events already leave the pickers.
- Dashboard (web) changes.
- Changing how played parties behave (ratings, FFLogs, swaps).

## Anti-goals

- **Re-pinging the role.** The card is edited, never reposted.
- **Losing scoring data.** Cancel and finish never delete parties or ratings.
- **Spamming party threads.** The cancel notice is posted once, only after the undo window on parties that still haven't ended, and never if the cancel was undone.
- **A card that lies.** A card that couldn't be edited is retried with the current state, not the state at the time it failed.

## Approaches considered

**Keeping the card current.**
- **Picked:** one function renders the card from the database and edits the message only when the result differs from the last edit. Every action that changes the event calls it, and the minute loop calls it to catch cutoffs and finishes that happen by time.
- Minute loop only: rejected, because the card would lag up to a minute behind an organizer's click.
- Reposting on change: rejected, because it re-pings and buries the original.

**Finished: worked out or stored.**
- **Picked:** worked out. An event is finished when `status = 'closed'` and its last slot's scheduled end has passed. It can't drift, and the `status` CHECK stays as it is.
- Stored as a status: rejected, because it needs the CHECK widened, and something has to keep it right when cutoffs or days change.

**Cancel: what it touches.**
- **Picked (Emi):** played days stay; the rest are cancelled; undo for a short while; thread notice only after that.

## Design

### Storage (migration `0028_event_lifecycle.sql`, `REQUIRED_SCHEMA_VERSION = 28`)

- `run_days.planned_cutoff_utc TEXT`, backfilled from `cutoff_utc`. It is the cutoff the organizer planned. Close sets only
  `cutoff_utc`; Change cutoff, event creation and Change days set both.
- `run_days.cancelled_utc TEXT`: the day was cancelled.
- `runs.cancelled_utc TEXT`, `runs.cancelled_by TEXT`, `runs.cancel_undo_until_utc TEXT`, `runs.cancel_notice_utc TEXT`
  (the cancel notices were handled).
- `runs.card_hash TEXT`: hash of the last card content edited in, so unchanged cards are not re-edited.
- `players.tz_asked_utc TEXT`: the player answered the first-signup timezone question, keeping the default counts. Players who already have a `tz` are treated as asked.
- `run_log (id identity PK, run_id INTEGER REFERENCES runs ON DELETE CASCADE, at_utc TEXT, actor_id TEXT NULL (NULL =
  the bot), action TEXT, detail JSONB)`, indexed on `(run_id, at_utc)`.

### Phases (worked out, in `services.py`)

`event_phase(ctx, run)` returns one of the following:

| Phase | When |
|---|---|
| `draft` | the event hasn't been opened |
| `open` | the event is open |
| `closed` | closed, and its last slot hasn't ended yet |
| `finished` | closed, and its last slot has ended |
| `cancelled` | `cancelled_utc` is set |

A cancelled event is `undoable` while `now < cancel_undo_until_utc`.

- Organizer pickers (`live_runs`) show `draft`, `open`, `closed`, and `cancelled` while undoable.
- Player pickers are unchanged: open events with a day taking signups.
- `/myschedule` lists open and closed events (so it still shows an event while its parties play), else the newest.

### Close and reopen

- **Close event**, **Close this day**: a confirm step (same pattern as the current Delete confirm). Then, as today, `cutoff_utc = now`
  and a snapshot. `planned_cutoff_utc` is untouched. Logged.
- **Reopen event** replaces the disabled "Event closed" toggle, in phase `closed` only.
  - Every day that isn't exported, isn't cancelled, and has `planned_cutoff_utc > now` gets `cutoff_utc = planned_cutoff_utc` and its snapshot cleared.
  - If at least one day reopened, `status = 'open'`. If none qualify, the action is refused, with a hint to use Change cutoff.
  - Logged.
- **Reopen day**, on the selected day, when the event is open or closed and the day was closed early (`cutoff_utc < planned_cutoff_utc`, the planned cutoff still ahead, not exported, not cancelled): the same restore for one day. It also reopens a closed event. Logged.
- **Change cutoff** stays, sets both columns, and is refused for finished or cancelled events. Logged.

### Auto-close

`run_edit.close_finished` (already on this branch) closes open events whose last slot ended. It now also:
- writes a log row with `actor_id NULL`;
- posts in the reminder channel: "**X** closed by itself; its last slot ended." If that post is refused, it is retried; a missing channel is skipped quietly (`find_channel`).

### Cancel

- **Cancel event** (organizer panel, confirm step, phases `open` or `closed`):
  - A day is *played* when its first slot start ≤ now. Every unplayed day gets `cancelled_utc = now`, and `cutoff_utc = now` if it was still open.
  - The event gets `cancelled_utc`, `cancelled_by`, `status = 'closed'`, and `cancel_undo_until_utc` = the earlier of `now + cancel_undo_minutes` (config, default 15) and the first slot start among approved parties on cancelled days.
  - If no day is unplayed, Cancel is refused: the event finishes by itself.
  - Logged.
- **Undo cancel** (panel, and on the cancel reply, while undoable):
  - clears the cancel fields and the days' `cancelled_utc`;
  - restores the days' cutoffs as Reopen does, so `status` returns to `open` if any day reopened, else stays `closed`.
  - Logged.
- **After the window** (minute loop): for each cancelled event past `cancel_undo_until_utc` with `cancel_notice_utc` unset, every approved party on a cancelled day gets, in its thread (Emi's tone; text to agree on):
  > This event was cancelled. You can still play this party if you want to, and you can still press Help if something comes up, but an organizer might not be around to help.

  Then `cancel_notice_utc` is set. A refused post goes through `retries.add` (its runner skips a party that has ended
  meanwhile). A party that has already ended, or has no thread, is skipped.
- **Parties on cancelled days** keep their status and thread, and the Help button still works.
  - Confirmation reminders skip them.
  - Rating prompts, auto-end and FFLogs party lookups stay as they are, since the party may still play.
- **Cancelled days** are refused by `/draft export`, `/draft import` and `/draft approve`, and reminders skip them.

### Delete

Removed from the `/run edit` panel. It becomes `/debug delete_event name` (only with `DEBUG_COMMANDS=1`), keeping
today's confirm step and behaviour.

### The announcement

- `render_card(ctx, run) -> (content, embed, view)` replaces `announcement()`.
- The view holds persistent buttons:
  - `ann:signup:<run_id>` and `ann:sched:<run_id>`, which are `DynamicItem`s registered in `setup_hook`;
  - Sign up opens the availability view for that run (refusing with the usual reason when no day takes signups);
  - My schedule shows that run's schedule lines.
- `refresh_card(ctx, run)`:
  - If the event has no `announce_message_id`, it does nothing.
  - It renders and hashes the card (content + embed dict + button set). If the hash equals `card_hash`, it stops.
  - Otherwise it edits the message, then stores the hash.
  - **Forbidden:** `retries.add(kind="announce_edit", key=run_id)`. The runner re-renders, so the retry always carries the current card, and only one pending edit exists per event.
  - **NotFound** (message deleted): `announce_message_id` is cleared, and the edit stops quietly.
- **Who calls `refresh_card`:**
  - open, close, reopen, close day, reopen day, change cutoff, change days, cancel and undo;
  - `/draft approve`, for "parties posted";
  - the minute loop, for events in phases `open`, `closed` and undoable `cancelled`, plus one last pass when an event becomes finished or its cancel window ends.
  
  The hash keeps the loop to almost no edits.
- **Announcements posted before this change** get their buttons on their first refresh.

### Log

`db.log_run(run_id, actor_id, action, detail=None)`. `/run status` ends with the last 5 entries, for example "Dec 11 20:05 — @Emi
closed the event" or "the bot closed the event (last slot ended)".

## Constraints

- **Schema:** additive migration only; `REQUIRED_SCHEMA_VERSION` is bumped in the same change.
- **Discord time limits:** handlers answer within 3 s, and card edits happen after the reply where possible.
- **Text:** player-facing text in Emi's tone.
- **Docs:** `docs/running-events.md` is updated (the panel, cancel, missing permissions list, auto-close).
- **Tests:** each behaviour gets a test written first; Discord is faked as in the existing tests (no real Discord).

## Calls I made (check these)

- The undo window is 15 minutes (`cancel_undo_minutes`), or shorter when a cancelled party starts sooner.
- A day counts as played once its first slot has started.
- Parties on cancelled days still get rating prompts, auto-end and FFLogs lookups. Only confirmation reminders stop.
- The card shows "parties posted" per day as text, with no thread links.
- Cancelled events are hidden from organizer pickers once undo has expired. They remain reachable by name (`/run edit name:`).
- Reopen day appears only when the day was closed early and its planned cutoff is still ahead.

## Left to the builder

- Button labels' emoji and exact card wording, other than the cancel notice.
- How the confirm step looks, as long as it matches the existing Delete confirm.
- Where the minute-loop steps sit in `reminder_loop`, each in its own try/except.
