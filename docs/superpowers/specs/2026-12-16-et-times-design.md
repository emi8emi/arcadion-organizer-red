# Times people coordinate on: ET plus your own time

## Why

Players and organizers live in many timezones but plan around one clock. Since #42 the signup dropdown names every slot
in New York time ("8:00 PM ET") with the player's own time under it, so people can name a slot to each other. The rest
of the bot still shows times one of three ways: Discord timestamps (each viewer's clock, no shared name), New York
24-hour times, or the organizer's own zone. An organizer setting up an event in Brazil can't tell players "the 8 PM
slot"; a player in a thread can't tell the party "we start at 8:00 PM ET".

Emi: "things that require organization between timezones need to show ET", "an organizer can set their own timezone
and things show ET + their time".

## Rule

Every time people coordinate on (a slot or party start, a closing time, an opening time) shows **ET first, 12-hour**
("8:00 PM ET"), then the reader's own time.

- **Message text** (posts, replies, threads, cards, panels): `Tue 29 Dec, 8:00 PM ET (your time: <t:…:f>)`, or
  `8:00 PM ET (your time: <t:…:t>)` where the day is already said. The Discord tag shows each reader their own clock,
  so it works in shared posts too.
- **Plain text** (dropdowns, form labels and checklist, button labels): `8:00 PM ET · yours Tue 1:00 AM` from the
  reader's saved timezone (`user_tz`); the "yours" part is left out for New York. Shared plain text (thread names,
  the public grid card, buttons everyone sees) is ET only.
- **Tables in code blocks** (heatmap, grid card): ET 12-hour, with one line per day saying how the reader's clock
  differs ("your time is ET +5h"), left out for New York.
- **Typing:** party times are typed in ET (the form says so). Closing and opening times stay typed on the
  organizer's own clock, labelled with its friendly name; the preview shows them back as ET + yours.

Left as plain Discord timestamps (nobody plans around them): "Started …", "ends automatically at …", "Undo cancel works
until …", relative times ("closes in 2 hours"), key expiry, FFLogs status, change logs, log lines.

## Approaches

1. **(chosen)** Shared helpers in `services.py`, applied site by site. Small, explicit, testable per string.
2. A Discord-timestamp-only pass (no ET): fixes nothing about naming a time to each other.
3. Rendering times per viewer in shared posts: impossible in a shared message.

## Non-goals

No change to what is stored or how typed times are read; no dashboard web work; `/settings` and the timezone
autocomplete keep raw zone names.
