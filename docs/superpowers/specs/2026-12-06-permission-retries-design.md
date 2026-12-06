# Retrying Discord actions that failed for missing permissions

Status: approved direction by Emi 2026-12-06 ("move into another PR"); short design, builder's calls marked.

## Why

In the first real test, missing permissions made the event opening message, thread creation and something else fail
once and never again: fixing the permission did not help, everything had to be redone by hand or by restarting.
A missing permission is something an organizer fixes in a minute; the bot should then finish the job by itself.

## Goals, non-goals

- Goal: a Discord action that fails with **Forbidden** (missing permission or access) is never final. It is stored,
  retried every `retry_minutes` (10), and done as soon as the permission is there.
- Goal: organizers are told once per problem (server + channel) in the reminder channel, naming the permission and
  the channel, and told again when it works.
- Goal: `/settings retry` tries everything pending for the server now and lists what still fails.
- Non-goal: retrying other errors (gone channels are given up as today; outages are already retried where it
  matters: export and confirmation reminders, `/draft approve` again).
- Anti-goal: spamming Discord or the organizers every minute.

## Approaches

- **One stored retry list (picked).** Table `discord_retries` (kind, key, payload, guild, channel, what, attempts,
  next/last try, error); each failing place hands its action to `retries.add`; a minute-loop step runs what is due.
  Survives restarts, one place to show and retry.
- Per-feature "pending" columns (announce, rating, cleanup...): many migrations, no common notice or retry command.
- In-memory retry: lost on restart, which is exactly the pain.

## Design

- **Kinds**, each idempotent, keyed so the same failure is stored once:
  `post_day` (run, day: re-runs posting the approved parties: threads, party messages, prompts),
  `announce` (run: the opening announcement), `rate_prompt` (thread, parties), `delete_thread` (thread),
  `thread_members` (thread, add/remove ids), `thread_note` (thread, text, ping ids),
  `party_message` (party: refresh its message), `thread_prompt` (slot: ask for confirmations).
- **Where they come from:** `post_day_parties`, `openings.announce`, `post_rating_prompts`, `threads_cleanup`,
  `party_edit._update_thread`, `parties.refresh_party_message`, `confirmations.thread_prompt` add a retry when Discord
  answers Forbidden; the original caller's message to the organizer still says what failed, plus that it will retry.
- **Running:** every minute, due rows (next try ≤ now) are run. Success deletes the row. Forbidden again: attempts+1,
  next try in `retry_minutes`. The target gone (NotFound) or the thing no longer needed (party deleted, already
  posted): row deleted. After `retry_days` (7) a row is dropped with a log line.
- **Notices:** when a row is added and no other row of that server + channel is pending, the reminder channel gets
  "⚠ I'm missing permissions in <#channel> to <what> (needs <permission>). I'll retry every 10 minutes, or use
  /settings retry once it's fixed." When the last row of that server + channel succeeds: "✅ <#channel> works again;
  I finished what was pending." No reminder channel: only logged (and /settings retry still lists them).
- **`/settings retry`** (Manage Server): sets the server's rows due now, runs them, replies with what is done and
  what still fails. `/settings show` lists how many actions are pending.

Builder's calls: retry_minutes 10, retry_days 7; Forbidden only; one notice per server + channel.
