# /availability: empty slots and the Limits button stand out

**Why:** players thought leaving the slots dropdown empty was a valid signup (it isn't, and shouldn't be). Only
**Done** says so, and a player who closes the menu never sees it. One player asked for Limits to stand out like Roles.

**Goals:** an empty signup is obvious inside the menu itself; Limits looks like Roles and says what's set.
**Non-goals:** what counts as signed up (no slots = not signed up, unchanged); the Limits form's fields.
**Anti-goals:** nagging a player who has ticked slots on some days but not the one being edited (picking only some
days is fine).

## Approaches
1. **Mirror the roles treatment (picked):** warning line at the top, a placeholder that asks, a count on the day line,
   a green Limits button. Uses what players already learned from Roles.
2. A separate "Slots" page like Roles (toggle buttons): clearer ticking, but 25 slots don't fit as buttons and it's a
   bigger change than the complaint.
3. Block closing without slots: Discord can't stop a player dismissing an ephemeral message.

## Design
- **Warning** (both event modes), first line while the player has no ticked slot on any day:
  `⚠ **No time slots ticked yet.** Open the slots list below and tick every time you can make. With none ticked, you
  won't be placed in any party.` Shown with the roles warning when both apply (slots first: it's the one people miss).
- **Slots placeholder** on an open day: `Tick every slot you can make on <day>` (only visible while the day has none
  ticked: Discord shows placeholders only for empty selects). Locked days keep `<day> (locked)`.
- **Day line:** `Editing **<day>** (<closes>) · N ticked`.
- **Limits button:** green, `⚙ Limits: N/day`; before prog is picked grey, disabled, `⚙ Limits (pick prog first)`.
  The click guard ("Pick prog first") stays for stale menus.

## Left to the builder
Exact test placement; docs/running-events.md wording.
