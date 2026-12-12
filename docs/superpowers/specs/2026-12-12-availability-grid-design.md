# Availability events: bare-bones signups and a grid card

## Why

Availability events ("mode": "availability") are for getting a rough idea of when people are free in the near
future. Today they are a raid event with roles switched off: they still have per-day cutoffs, snapshots, close and
reopen steps, and the organizer result is a text table in `/run status`. None of that helps here. The event should be
bare: people tick slots, and organizers see a clear grid of who is free when.

## Approaches

- **A. Keep it an event, switch the machinery off for this mode** (chosen). It reuses creation (`/run create`, the
  guided form), the signup menu, timezones, the announcement and the `/run edit` panel. Cost: "if availability"
  checks in several places and the placeholder fight stay underneath; organizers and players don't see them.
- B. A separate poll system with its own tables and commands. Cleaner code, but it would re-build creation, the
  signup menu, timezones and the announcement for what is an event minus parts, about three times the work, and two
  copies of the signup menu would drift apart.

## Goals

- No cutoffs: a slot can be ticked until it starts. A day is open while any of its slots is still ahead.
- No snapshots, no export reminders, no close or reopen per day, no cutoff changes.
- Organizers see a grid card privately.
- Organizers can post a live grid card in a channel they pick; it updates itself.

## Non-goals

- No image (an embed card is enough), no drag-to-paint, no public grid by default.
- No roles, custom role lists, solver or parties for this mode.
- Raid events are unchanged.

## Design

### Signups
- For availability events, `day_accepts_signups` ignores the stored cutoff: a day is open while the event is open and
  its last slot hasn't started. The slot menu lists only slots that haven't started (ticks on started slots are kept
  and still count in the grid). Existing availability events behave the same way, with no data change.
- The spec refuses `cutoff` / `cutoff_at` for availability events ("availability events have no cutoff: each slot
  stays open until it starts"). The guided form skips its cutoff step for them. A stored cutoff is still written
  (the column is required); it is the day's last slot start and is never shown.
- Snapshots are not taken for availability events (the minute loop's snapshot candidates and `close_event` skip
  them).

### The panel (`/run edit`) for an availability event
- Kept: Open / Close event, Reopen event (while any slot is ahead), Edit details, Change days, Cancel event.
- Hidden: Close this day now, Reopen this day, Change cutoff.
- New: **Live grid** (see below); it reads **Stop live grid** while one is posted.

### The grid card (an embed)

```
UWU week 1 — availability                       12 people · groups of 8
Times in São Paulo time · 🟩 a full group  🟨 half or more  🟥 fewer  ⬛ nobody
Best: Tue 3 20:00 (9) · Mon 2 20:00 (8) · Tue 3 18:30 (8)

Mon 2            Tue 3            Wed 4
`17:00` 🟥 2     `17:00` 🟨 5     `17:00` ⬛
`18:30` 🟨 6     `18:30` 🟩 8     `18:30` 🟥 1
`20:00` 🟩 8     `20:00` 🟩 9     `20:00` 🟥 3
```

- One inline field per day (three per row, at most 25; events have at most 14 days). Each line is a slot: its time,
  a colored square and the number of people who ticked it.
- Colors are relative to the group size (`party_size`): 🟩 at least a full group, 🟨 at least half, 🟥 fewer,
  ⬛ nobody. The **Best** line names up to three slots with the most people.
- Times are shown in a timezone: a slot that falls on another weekday there gets its weekday, as in the signup menu.
  Days stay New York days, as everywhere else.
- Slots that have started are shown dimmed (time struck through) but keep their count.

### Organizers only, privately
- `/run status` on an availability event answers with the grid card, privately, in the organizer's own timezone.
- Under it, a day picker lists who is free in each slot of that day (the names part of today's `/run status day:`).

### Live grid in a channel
- **Live grid** on the panel asks for a channel (a channel picker; a channel of another server is refused), posts the
  card there in the server's timezone (`/settings` timezone, else New York) and stores the channel, message and a
  hash of the card on the run (new migration, `REQUIRED_SCHEMA_VERSION` bumped).
- The minute loop edits it when the card's hash changes, so it is at most a minute behind.
- **Stop live grid** deletes the message and stops updating.
- When the event finishes or is cancelled, the card gets one last update (marked finished or cancelled) and stops.
- A deleted message stops the updates quietly. A missing permission goes through the existing retry queue, which
  tells organizers once.

## Left to the builder
- Exact wording of labels and notes, within the player-facing tone.
- Where the card-building code lives (a new module next to `heatmap.py` is expected).
- Docs: `docs/event-spec.md` and `docs/running-events.md` updated with the above.
