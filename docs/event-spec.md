# Event spec (JSON)

Every event is one JSON document, version 1. The guided form builds it, `/run create` with a file reads it, `/run spec`
exports it, the dashboard can write it, and it is kept on the run (`runs.spec`, migration 0006). The shape is in
[`event-spec.schema.json`](event-spec.schema.json); `bot/events.py` `resolve` does the full check and lists
every problem at once.

```json
{
  "version": 1,
  "name": "UWU week 1",
  "content": "Ultima Weapon (Ultimate)",
  "first_start": "17:00",
  "last_start": "20:00",
  "slot_minutes": 90,
  "cutoff": {"time": "23:59", "days_before": 1},
  "cutoff_timezone": "America/Sao_Paulo",
  "days": [
    "2026-11-02",
    {"date": "2026-11-04", "first_start": "19:00", "last_start": "21:00", "slot_minutes": 120,
     "cutoff_at": "2026-11-03 18:00"}
  ],
  "announce": {"channel_id": "123", "ping_role_id": "456", "message": "Signups are open!",
               "open_at": "2026-11-01 12:00"}
}
```

* **Availability-only events (when2meet style, migrations 0007 and 0034):** `"mode": "availability"` (default
  `"roles"`) with an optional `"party_size"` (1 to 100, default 8) only collects who can make which slot. `content` is
  then optional. Players tick slots and nothing else (no roles, prog, limits or characters); there is no solver, draft,
  party, snapshot or export reminder, and those commands refuse such an event. **No cutoff:** `cutoff` and a day's
  `cutoff_at` are refused ("each slot stays open until it starts"); a day's stored cutoff is its last slot start, and
  events saved before keep resolving (their cutoff is ignored). `/run status` is a grid card (see
  `running-events.md`). `party_size` is refused for `roles` events: a role party's size and role mix come from
  `party` in `config.json` (custom role lists per event are not built yet). Runs keep a placeholder fight so the
  schema stays unchanged.
* Only `name` and `days` are required (and `content` for `roles` events). `days` is a list (a date, or an object that can override
  `first_start`, `last_start`, `slot_minutes` and `cutoff_at` for that day) or a range `{"from", "to"}`. Pick any
  days: skip some, or spread them over weeks, up to `max_run_days`.
* A day's slot starts are `first_start`, then every `slot_minutes`, up to and including `last_start`, at most 25 a day
  (a player's slot menu holds 25). They no longer have to sit on the old 08:00 grid. Slot times are in the grid timezone (`timezone` in `config.json`);
  `cutoff_at`, `cutoff.time` and `open_at` are read in `cutoff_timezone` (default: the grid timezone; the guided
  form fills in the organizer's own timezone). It must be a real zone name like Europe/London: legacy names like EST
  are refused.
* Unknown fields are refused, so a typo does not silently do nothing.
* `announce`: when the event opens (**Open event** in `/run edit`, or by itself at `open_at`) the bot posts the message in `channel_id`,
  pinging `ping_role_id`, with each day's cutoff, once. It is two cards (embeds) with the buttons under them: the
  dates card (the title and one field per day with its cutoff), then the message card (`message`, the sign-up line,
  and a lyric footer when the server has a lyrics source, `/settings set lyrics`; luneby). The message card is left
  out when it would be empty. Cards posted before this layout switch to it at their next update. The role ping is the message text above the card, so it still notifies. An `open_at` that cannot happen (every day
  is past its cutoff) leaves a draft and tells the reminder channel. The bot needs View Channel and Send
  Messages there, and Mention Roles to ping.
* **For the dashboard:** write this JSON, or call the same resolver (`bot/events.py` has no Discord dependency), and
  insert the run through `runs`, `run_days` and `slots` as `create_run` does, storing the spec in `runs.spec`.
  Runs made before 0006 have `spec` NULL; `spec_from_run` rebuilds one.
