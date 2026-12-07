# Per-user timezones: design

Status: agreed with Emi on 2026-12-06. Not built yet.

## Why

The slot grid is in New York time, and so is most text the bot writes. A player in London or Sydney who opens
`/availability` sees "20:00 EST" and has to convert every slot in their head. `/availability timezone:` already
stores a timezone (`players.timezone`, `handlers.availability`), but nothing reads it. The command's describe text
also says "slot times already show in your local time", which is false. Organizers have the same problem in typed
inputs: Change cutoff and the event form expect New York time unless they type a timezone.

## Goals

- Pickers sent privately to one person show that person's time.
- Times an organizer types are read in the organizer's own timezone.
- Each server can set a default timezone, so its players don't each have to set one.
- Message text uses Discord timestamps (`<t:..>`) wherever Discord renders them.

## Non-goals

- Days stay New York days: the grid, cutoffs per day and the snapshot rules don't change. A per-server event
  timezone (approach C below) can come later and builds on this design.
- No change to the solver contract (export, fingerprint, party, phase cost).
- No dashboard work.

## Emi's answers

1. Event days stay New York days for now (approach B). A per-server event timezone can come later.
2. Anything sent privately to one person shows that person's timezone. This covers the `/availability` slot and
   day pickers and organizer panels. Shared labels (thread names, and buttons and selects on public messages) use
   New York time labelled "ET".
3. Typed times (Change cutoff, the event form, `open_at`) are read in the organizer's own resolved timezone and
   converted when saved. The form label or placeholder names that timezone. An invalid timezone is refused, never
   silently replaced.
4. Each server gets a default timezone, set with `/settings set timezone` and stored in `guild_settings`.
   Resolution order: the player's own timezone, then the server default, then New York. Unlike channels, the server
   default may apply to every guild.
5. Storage is a new nullable column in migration 0025, where NULL means never set.
   `REQUIRED_SCHEMA_VERSION = 25`.

## Approaches considered

- **A. Display only.** Use Discord timestamps wherever markdown renders. It's small, but select options, buttons
  and modal defaults can't render `<t:..>`, so the `/availability` picker stays in New York time. Rejected on its
  own; it's included in B.
- **B. Per-user timezone for labels and typed input, plus A.** Chosen. It touches about 10–12 files and adds
  roughly 300–400 lines with tests.
- **C. Per-run grid timezone.** This is the largest change: the grid, cutoffs and heatmap would all follow the
  run's timezone. It's only worth doing once a server outside New York runs events, and it can be built on B.

## Schema (migration `0025_user_timezones.sql`)

0022–0024 are used by `announce-and-party-times` (PR #25), so this change takes 0025 and is stacked on that branch.
If that branch doesn't merge first, renumber before merging.

```sql
ALTER TABLE players ADD COLUMN tz TEXT;              -- IANA name; NULL = never set (use the server default)
ALTER TABLE guild_settings ADD COLUMN timezone TEXT; -- IANA name; NULL = New York
```

- Leave `players.timezone` (NOT NULL DEFAULT 'America/New_York') alone. Every existing row holds New York, so its
  value can't tell "chose New York" apart from "never set".
- `/availability timezone:` writes `players.tz` from now on. Copy no old values over: nothing ever read them, and
  the only users who changed one away from New York are a handful who can set it again. Note in the README that the
  old column is unused, and drop it in a later migration once nothing depends on it.
- Add `timezone` to `GUILD_SETTING_KEYS` in `bot/db.py`.

## Where the timezone is resolved

Use one helper in `bot/services.py`:

```python
def user_tz(ctx, user_id, guild_id) -> str:
    """The player's own tz → the server's /settings timezone → ctx.cfg["timezone"] (New York)."""
```

- Read the server default with `ctx.db.guild_setting(guild_id, "timezone")` directly, not through
  `server_setting()`. That function's "home guild only" fallback exists for channels and roles; here every guild
  falls back to New York.
- Add `shared_tz(ctx) = ctx.grid.tz` for public labels, with the abbreviation shown as "ET". Keeping it a function
  leaves room for approach C.
- Stop `valid_timezone` from accepting anything `ZoneInfo()` loads. Accept only names in `available_timezones()`,
  so "EST" and other legacy aliases are refused. Every timezone input uses it.

## Changed surfaces

| Surface | Change |
|---|---|
| `/availability` (`commands.py`, `handlers.py`) | Attach the existing `timezone_autocomplete` (`commands.py:18`, defined but never used). Store `players.tz`. Fix the describe text. Reply with the resolved timezone and an example slot. |
| `/availability` slot and day selects (`views.py:83`, `:122`) | `_zone()` returns `user_tz` for the interacting user instead of `cfg["timezone"]`. A slot that falls on another calendar day locally shows the day too ("Sat 01:00"). |
| Organizer panels sent privately (hub, slot editor, holdbacks, run_edit's day view `run_edit.py:313`) | Times in message text become `<t:..>`. Times in selects and labels use `user_tz`. |
| Heatmap (`heatmap.py:103`, `:144`) | Shared output stays in New York time, labelled "ET". It's grid-shaped, so converting it is part of C. |
| Change cutoff (`run_edit.py:62`, modal `:323–329`) | Without a typed timezone, use the organizer's `user_tz`. A timezone that is typed but invalid is refused with a message; today it silently falls back to New York (`run_edit.py:64`). The modal's current value and description name that timezone. |
| Event form (`event_form.py:280`, `:343`) | The Timezone field defaults to the organizer's `user_tz`, not `cfg["timezone"]`. The value is stored as the spec's `cutoff_timezone`, so `events.py` needs no new field. `open_at` is read in the same timezone (already the case). |
| `/settings set timezone` / `settings show` / `settings clear` | New key, validated with `valid_timezone`. |
| Thread names and buttons on public messages | Stay New York time; the label reads "ET" instead of EST/EDT. |
| `grid.parse_local_datetime` (`grid.py:91`) | Takes `now` as an argument (callers pass `ctx.now()`) instead of calling `datetime.now`, so "today"/"tomorrow" can be tested. It refuses times that don't exist (see below). |

Already fine and unchanged: confirmation DMs, party posts, announcements and `/myschedule`, which already use
`<t:..>`.

## DST pitfalls and the tests that pin them

- **US/EU mismatch.** In March (US switches on the 2nd Sunday, EU on the last) and late Oct to early Nov, London is
  4 h ahead of New York instead of 5. Test: a 20:00 ET slot in that window is labelled 00:00 for a London user, not
  01:00.
- **A slot crossing midnight.** A Sydney or London user's local time for a late New York slot falls on the next
  local day. Test: the label carries the local weekday, and the day select still groups by the New York day.
- **Sydney** (southern hemisphere, opposite DST). Test: a slot shows the right offset in both January and July.
- **Fallback order.** Tests: player tz set → it's used; player NULL with a server tz → the server's; both NULL →
  New York; a server tz set in guild A doesn't apply in guild B.
- **Refused invalid timezone.** Tests: "EST", "Mars/Base" and "" with a non-empty value are refused by
  `/availability`, `/settings set timezone`, Change cutoff and the event form; none falls back silently.
- **Spring-forward gap.** `parse_local_datetime` uses `fold=0`, so 02:30 on a spring-forward day silently becomes
  03:30. Detect it with a round trip (local → UTC → local ≠ input) and refuse with "that time doesn't exist on that
  day". Test: New York 2027-03-14 02:30 is refused. The fall-back hour stays `fold=0` (the first occurrence), as
  documented.
- **`now` injection.** Test: "tomorrow 18:00" for a Sydney organizer, with a fixed `NOW` where Sydney is already
  on the next date.

## Left to the builder

- The exact column name (`players.tz` vs. `timezone_name`): pick one and use it everywhere.
- Whether a player with no timezone gets a one-line hint in the `/availability` reply ("times shown in New York;
  set yours with `timezone:`").
- How organizer panels look after the change (which lines become `<t:..>` and which stay labels).
- Updating `README.md` (schema, Settings table), `docs/running-events.md` (typed times are in your timezone) and
  `docs/event-spec.md` (`cutoff_timezone` default) in the same change.
- Migration number: confirm 0025 is still free when merging.
