# Organizer screens: plain wording and a step checklist in /run create

## Why

An organizer found `/run create` confusing. Two causes, from their feedback via Emi:

1. **Wording.** Bot jargon ("X candidate slots", "cutoff", "Days before each day", "Last slot starts at or before") and
   date examples like `2026-11-01`, which can be read as 1 Nov or 11 Jan. The player menus got a plain-language pass;
   the organizer screens didn't.
2. **Order inside the create form.** Every control shows at once, so it isn't clear what to do first. The
   **Announce** button read as something to press *after* creating the event (it actually sets where and when the
   event opens, before creating it).

They let the bot open the event by itself (Open signups at), so `/run edit` wasn't part of their trouble; it gets the
wording pass only. Success: an organizer who has never seen the form can fill it in top to bottom without asking.

## Approaches

- **A. A checklist on the same screen.** Chosen. One message as today; numbered steps that fill in, the next step's
  button highlighted, day menus hidden until step 1 is done. Every step stays reachable, so going back is one click.
- **B. One screen per step with Next / Back.** The order can't be misread, but going back to an earlier step takes
  several clicks, "Change one day" fits no single page, and it rewrites the form and most of its tests.
- A single form with every field is impossible: Discord forms hold 5 fields, this needs about 15.

## Design

### The create form

```
New event
Fill in the steps in order. Each one has defaults you can keep.
Nothing is saved until you press Create event.

1 ✅ Basics: UWU week 1 · UWU · Mon 02 Nov – Sun 08 Nov (7 days)
2 ⬜ Times: parties start from 08:00 to 22:30, 90 minutes each (default)
3 ⬜ Signups close: 23:59 the day before each day, New York time (default)
4 ⬜ When & where it opens: not set. The event stays hidden from
     players until you open it with /run edit.

[Days of the event ▾]  [Change one day ▾]      ← only after step 1
[1 Basics] [2 Times] [3 Signups close] [4 When & where it opens]
[Create event] [Cancel]
```

- ✅ = the organizer set something in that step; ⬜ = defaults (fine to keep; the line says "(default)").
- The first step not set yet has the blue button; the others are grey. Before step 1 only **1 Basics** is blue.
- The two day menus appear only once step 1 is done (no greyed-out "Set the dates first").
- **Create event** is greyed out until step 1 is done; the checklist line says why. Problems found by the preview
  are listed under the checklist, as today.
- Availability events have no closing time: their steps are 1 Basics, 2 Times, 3 When & where it opens.
- Under the checklist, one line per day, plainly: `Mon 02 Nov: 10 party times, 08:00–22:30, signups close Sun 01 Nov
  23:59`.
- **Announce** becomes **4 When & where it opens**; its form is titled "When and where signups open", with fields
  Channel for the sign-up post, Role to ping, Message on the post, Open signups at.
- The other buttons: **1 Basics**, **2 Times**, **3 Signups close**. Form fields lose jargon ("Last party starts at or
  before" → "Last party starts at", "Days before each day" → "How many days before").

### Wording on every organizer screen

Create, `/run edit`, `/run hub`, `/run status`, `/draft` replies, opening notices, slash-command descriptions.

| Today | Becomes |
|---|---|
| cutoff (noun) | closing time ("signups close" where it reads better) |
| Change cutoff | Change closing time |
| X candidate slots | X party times |
| an event in status "draft" | not open yet |
| snapshot (in organizer text) | the signups saved when the day closed |
| `like 2026-11-02` | `as YYYY-MM-DD, like 2026-12-31` |
| `like 2026-11-01 23:59` | `as YYYY-MM-DD HH:MM, like 2026-12-31 20:00` |

- Dates the bot shows stay written out ("Thu 31 Dec").
- Errors from the event check name the form field first and the spec key after, since the same errors serve JSON
  specs: "Open signups at (announce.open_at) must look like 2026-12-31 20:00."
- Command names in text stay, each with a few words on what it does.
- The solver's "draft" (`/draft …`) keeps its name: it's a command.

## Not changing

- What anything does, the order of `/run edit` or the hub, the event spec format, player-facing text.

## Left to the builder

Exact wording of each line beyond the table above, following Emi's tone (warm, direct, second person, short).
