# One thread per party, deleted N days after the party ends

Status: pre-approved by Emi 2026-12-06 (review later).

## Why

Approved parties are posted in one public thread per time slot, so every party of a slot shares one busy thread:
confirmations, help requests and rating buttons of all parties mix. Emi wants **less noise**: one public thread per
party. Old threads pile up in the parties channel, so the bot also **deletes a party's thread N days after the party
ends** (N per server in `/settings`, default 2). The rating window follows the thread's lifetime.

## Goals, non-goals

- Goal: each approved party gets its own public thread (`<run> · <day> <time> · Party <n>`), with its party message,
  its confirmation request and reminders, its help pings, its rate button and the slot editor's pings.
- Goal: `/settings set thread_cleanup_days:N` (default 2 for every server, 0 = never). Each minute the bot deletes
  the threads of parties that ended more than N days ago (ended = the End button, else the slot's end).
- Goal: the rating window closes when the thread is deleted: party end + N days; N = 0 keeps `vote_window_hours`.
- Non-goal: private threads (Emi: public, the point is less noise).
- Non-goal: moving parties that are already posted. They keep their shared slot thread (fallback), which is deleted
  once all its parties are past N days.
- Anti-goal: crashing or retrying forever when a thread is gone or the bot lacks Manage Threads.

## Approaches

- **Per-party threads with a slot-thread fallback (picked).** `parties.thread_id` (new); anything that posts to "the
  party's thread" uses it, else the slot's thread. Confirmation prompts get a per-party table, because
  `confirm_prompts` is keyed by (slot, kind) and the schema must stay additive.
- Keep one slot thread with a sub-message per party: no less noise, which is the point.
- Migrate old slot threads into party threads: Discord cannot move messages; would mean reposting everything.

## Design

- **Schema (migration 0020, additive):** `parties.thread_id TEXT`, `parties.thread_deleted_utc TEXT`,
  `slots.thread_deleted_utc TEXT`, `guild_settings.thread_cleanup_days INTEGER`, table
  `party_confirm_prompts (party_id PK → parties ON DELETE CASCADE, channel_id, message_id, posted_utc, reminded_utc)`.
- **Posting** (`post_day_parties`): per party without a message: create (or reuse) its thread, post the party message,
  then its confirmation prompt. A party created later in the slot editor goes through the same function.
- **Confirmations:** the Confirm button stays slot-level (it records the presser's own answer). In a party thread the
  prompt lists only that party; pings only its members. `thread_prompt(slot)` posts per party thread (legacy parties:
  the slot thread as before); `refresh_prompts` and reminders cover both.
- **Everything else that names the thread** (help, rate button, DM after confirming, `/myschedule`, dashboard links,
  slot editor pings) resolves the party's thread, else the slot's.
- **Ratings:** each party's rate button goes into its own thread. `window_closes` uses N days when cleanup is on.
- **Cleanup** (minute loop step): party threads with `party_end + N days <= now` and not yet deleted → delete, mark
  `thread_deleted_utc`. Slot threads → same once every approved party of the slot qualifies. A thread already gone
  counts as deleted. Missing permission: mark it handled and tell the organizers once in the reminder channel.
- **Setting:** `thread_cleanup_days` is a number, so its default (`config.json`, 2) applies to every server (no leak:
  it is not a channel or role). `/settings show` lists it.

## Left to the builder

Exact wording of messages; where the per-party helpers live; how the cleanup notice is de-duplicated (once per guild
per bot run is enough).
