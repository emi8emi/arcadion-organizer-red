"""/run edit: one private panel to open, close and adjust an event.

The functions at the top do the work and return the text to show; the panel (`RunEditView`) and the plain handler
entry points (`handlers.run_open`, `run_close`, `run_extend`) both call them, so they cannot disagree.
"""
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import discord

from . import event_form, events, handlers, openings, retries
from .db import DuplicateRun, parse_iso
from .grid import parse_local_datetime
from .services import joined, cancel_undoable, cutoff_of, event_phase, find_channel, organizer_runs, server_setting, status_label, day_label, day_state, et_dated, et_msg, et_plain, tz_display, user_tz, valid_timezone
from .snapshots import ensure_snapshot
from .views import RunPickerView

MAX_NAME = 60


# ---------------------------------------------------------------- the actions (text in, text out)

async def open_event(ctx, run, actor_id=None):
    """Open a draft. Returns (ok, text)."""
    return await openings.open_run(ctx, run["guild_id"], run, actor_id)


def close_event(ctx, run, actor_id=None, action="close"):
    """Close signups for every remaining day and the event itself. Each day's planned cutoff is kept, so Reopen
    can bring it back."""
    if run["status"] != "open":
        return f"**{run['name']}** is not open."
    now = ctx.now()
    with ctx.db.conn:                                 # all of it or nothing: a crash never leaves it half closed
        for row in ctx.db.run_days(run["id"]):
            if now < cutoff_of(row):
                ctx.db.set_cutoff(run["id"], row["day"], now)
                if run["mode"] != "availability":     # availability ticks are always read live
                    ctx.db.take_snapshot(run["id"], row["day"], ctx.cfg, now)
            else:
                ensure_snapshot(ctx, run, row["day"])     # closed earlier but the loop has not got to it
        ctx.db.set_run_status(run["id"], "closed")
        ctx.db.log_run(run["id"], actor_id, action, now)
    n = len({r["discord_id"] for r in ctx.db.tick_rows(run["id"])})
    return (f"**{run['name']}** is closed for every day, with {n} players signed up. "
            "Check /run status, then /draft export each day (the file the solver reads)." if run["mode"] == "roles" else
            f"**{run['name']}** is closed for every day, with {n} people signed up. Check /run status for the result.")


async def close_finished(ctx):
    """Minute loop: an open event whose last slot has ended closes by itself, as if an organizer pressed Close
    event (every day's snapshot is taken). Until then it stays open, so it still shows in /myschedule while its
    parties play. The organizers are told in the reminder channel, unless it ended over a day ago (an event left
    open from before auto-close existed closes quietly). Returns the run ids it closed."""
    now, closed = ctx.now(), []
    for run_id, end in sorted(ctx.db.open_run_slot_ends().items()):
        if now >= end:
            run = ctx.db.run(run_id)
            try:
                close_event(ctx, run, None, "auto_close")
            except Exception:                      # one broken event must not hold back the others every minute
                logging.getLogger("raidbot").exception("auto-closing event %s failed", run_id)
                continue
            closed.append(run_id)
            if now - end <= timedelta(days=1):
                await tell_organizers(ctx, run["guild_id"], f"**{run['name']}** closed by itself; its last slot ended.",
                                      key=f"autoclose:{run_id}")
    return closed


async def tell_organizers(ctx, guild_id, text, *, key):
    """Post `text` in the server's reminder channel. A missing permission is retried; no channel set (or one that
    is gone) means there is nobody to tell."""
    if not joined(ctx, guild_id):
        return False
    channel_id = server_setting(ctx, guild_id, "reminder_channel_id")
    channel = await find_channel(ctx, channel_id, warn=False)
    if channel is None:
        return False
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        return True
    except discord.Forbidden as e:
        await retries.add_if_forbidden(ctx, e, "organizer_note", key, guild_id=guild_id, channel_id=channel_id,
                                       what="post a note for the organizers", payload={"text": text,
                                                                                    "guild_id": str(guild_id)})
        return False


@retries.runner("organizer_note")
async def _retry_organizer_note(ctx, payload):
    channel = await find_channel(ctx, server_setting(ctx, payload["guild_id"], "reminder_channel_id"), warn=False)
    if channel is None:
        return None
    await channel.send(payload["text"], allowed_mentions=discord.AllowedMentions.none())
    return True


def close_day(ctx, run, row, actor_id=None):
    """Close one day's signups now (its planned cutoff is kept for Reopen day)."""
    if run["status"] != "open":
        return f"**{run['name']}** is not open."
    now = ctx.now()
    if now >= cutoff_of(row):
        return f"{day_label(row['day'])} is already closed."
    ctx.db.set_cutoff(run["id"], row["day"], now)
    ctx.db.take_snapshot(run["id"], row["day"], ctx.cfg, now)
    ctx.db.log_run(run["id"], actor_id, "close_day", now, detail={"day": row["day"]})
    if run["mode"] == "availability":
        return f"Signups for {day_label(row['day'])} are closed now."
    return (f"Signups for {day_label(row['day'])} are closed now and their roles, prog and limits are saved. "
            f"Next: `/draft export day:{row['day']}`.")


def _reopenable(ctx, row, now):
    """A day Reopen can give back: closed before its planned cutoff, which is still ahead; not exported or cancelled."""
    planned = row["planned_cutoff_utc"]
    return (planned is not None and not row["exported_utc"] and not row["cancelled_utc"]
            and cutoff_of(row) <= now < parse_iso(planned))


def _restore_cutoffs(ctx, run, days, now):
    """Give each of `days` (run_days rows) its planned cutoff back and drop its snapshot. Returns the days restored."""
    done = []
    for row in days:
        if _reopenable(ctx, row, now):
            with ctx.db.conn:                         # never a reopened day that keeps its old snapshot
                ctx.db.set_cutoff(run["id"], row["day"], parse_iso(row["planned_cutoff_utc"]), reset_export=True)
                ctx.db.clear_snapshot(run["id"], row["day"])
            done.append(row["day"])
    return done


def can_reopen_day(ctx, run, row):
    return event_phase(ctx, run) in ("open", "closed") and _reopenable(ctx, row, ctx.now())


def reopen_event(ctx, run, actor_id):
    """Undo Close event: every day still before its planned cutoff takes signups again."""
    if event_phase(ctx, run) != "closed":
        return f"**{run['name']}** is not closed."
    now = ctx.now()
    done = _restore_cutoffs(ctx, run, ctx.db.run_days(run["id"]), now)
    if not done:
        return ("No day can reopen: every day is past its planned closing time, exported or cancelled. "
                "Use Change closing time for a day you want back.")
    ctx.db.set_run_status(run["id"], "open")
    ctx.db.log_run(run["id"], actor_id, "reopen", now, detail={"days": done})
    return f"**{run['name']}** reopened: " + ", ".join(day_label(d) for d in done) + " take signups again."


def reopen_day(ctx, run, row, actor_id):
    """Undo Close this day: the day gets its planned cutoff back (and a closed event opens again)."""
    if not can_reopen_day(ctx, run, row):
        return f"{day_label(row['day'])} can't reopen this way. Use Change closing time."
    now = ctx.now()
    _restore_cutoffs(ctx, run, [row], now)
    if run["status"] == "closed":
        ctx.db.set_run_status(run["id"], "open")
    ctx.db.log_run(run["id"], actor_id, "reopen_day", now, detail={"day": row["day"]})
    return (f"{day_label(row['day'])} reopened: signups close "
            f"{et_msg(parse_iso(row['planned_cutoff_utc']))} again.")


CANCEL_NOTICE = ("This event was cancelled. You can still play this party if you like, and Help still works, but "
                 "an organizer may not be around.")


def cancel_event(ctx, run, actor_id):
    """Cancel every day that has not started; days already played stay as they are. Undoable for
    `cancel_undo_minutes`, or until the first cancelled party starts if that is sooner. Returns (ok, text)."""
    if event_phase(ctx, run) not in ("open", "closed"):
        return False, f"**{run['name']}** can't be cancelled now."
    now = ctx.now()
    unplayed = [r for r in ctx.db.run_days(run["id"])
                if (ctx.db.first_slot_start(run["id"], r["day"]) or now + timedelta(days=1)) > now]
    if not unplayed:
        return False, (f"Every day of **{run['name']}** has started already, so there is nothing to cancel; "
                       "it finishes by itself after its last slot.")
    days = {r["day"] for r in unplayed}
    for r in unplayed:
        if now < cutoff_of(r):
            ctx.db.set_cutoff(run["id"], r["day"], now)
        ctx.db.set_day_cancelled(run["id"], r["day"], now)
    starts = [parse_iso(p["start_utc"]) for p in ctx.db.parties(run["id"])
              if p["status"] == "confirmed" and p["slot_key"][:10] in days and parse_iso(p["start_utc"]) > now]
    until = min([now + timedelta(minutes=ctx.cfg.get("cancel_undo_minutes", 15))] + starts)
    ctx.db.set_run_cancel(run["id"], now, actor_id, until)
    ctx.db.set_run_status(run["id"], "closed")
    ctx.db.log_run(run["id"], actor_id, "cancel", now, detail={"days": sorted(days)})
    kept = len(ctx.db.run_days(run["id"])) - len(days)
    return True, (f"**{run['name']}** is cancelled: " + ", ".join(day_label(d) for d in sorted(days)) + "."
                  + (f" The {kept} day(s) already played stay as they are." if kept else "")
                  + f" Changed your mind? **Undo cancel** works until {discord.utils.format_dt(until, 't')}; after "
                    "that the parties on cancelled days are told in their threads.")


def undo_cancel(ctx, run, actor_id):
    """Take a cancel back while its window runs: the days are no longer cancelled and get their planned cutoffs
    back where those are still ahead. Returns (ok, text)."""
    if not cancel_undoable(ctx, run):
        return False, f"**{run['name']}** can't be un-cancelled any more; its undo window is over."
    now = ctx.now()
    days = [r["day"] for r in ctx.db.run_days(run["id"]) if r["cancelled_utc"]]
    ctx.db.clear_run_cancel(run["id"])
    rows = [r for r in ctx.db.run_days(run["id"]) if r["day"] in days]
    restored = _restore_cutoffs(ctx, run, rows, now)
    if restored:
        ctx.db.set_run_status(run["id"], "open")
    ctx.db.log_run(run["id"], actor_id, "undo_cancel", now, detail={"days": days})
    return True, (f"**{run['name']}** is back on." + (" Signups are open again for " + ", ".join(
        day_label(d) for d in restored) + "." if restored else " Its signups stay closed."))


async def send_cancel_notices(ctx):
    """Minute loop: once a cancel can't be undone any more, every party on a cancelled day that hasn't ended is
    told in its thread. Returns the number of notices posted."""
    from .parties import thread_of
    now, sent = ctx.now(), 0
    for run in ctx.db.cancel_notices_due(now):
        if not joined(ctx, run["guild_id"]):        # still due once the bot is back in that server
            continue
        days = {r["day"] for r in ctx.db.run_days(run["id"]) if r["cancelled_utc"]}
        for party in ctx.db.parties(run["id"]):
            if party["status"] == "confirmed" and party["slot_key"][:10] in days:
                sent += await _post_cancel_notice(ctx, run, party, thread_of)
        ctx.db.set_cancel_notice(run["id"], now)
    return sent


async def _post_cancel_notice(ctx, run, party, thread_of):
    thread = await thread_of(ctx, party)
    if thread is None:
        return 0
    try:
        await thread.send(CANCEL_NOTICE)
        return 1
    except discord.Forbidden as e:
        await retries.add_if_forbidden(ctx, e, "cancel_notice", str(party["id"]), guild_id=run["guild_id"],
                                       channel_id=thread.id, what="post the cancel notice in a party thread",
                                       payload={"party_id": party["id"]})
        return 0
    except Exception:                  # one broken thread must not hold back (and so repeat) the other notices
        logging.getLogger("raidbot").exception("posting the cancel notice in party %s failed", party["id"])
        return 0


@retries.runner("cancel_notice")
async def _retry_cancel_notice(ctx, payload):
    from .parties import thread_of
    party = ctx.db.party(payload["party_id"])
    if party is None or party["status"] != "confirmed":
        return None                                       # gone, or the party has ended meanwhile
    thread = await thread_of(ctx, party)
    if thread is None:
        return None
    await thread.send(CANCEL_NOTICE)
    return True


def move_cutoff(ctx, run, row, new_cutoff, timezone=None, default_tz=None, actor_id=None):
    """Move one day's cutoff (this also reopens a day that already closed, and a closed event). The time is read in
    the typed `timezone`, else `default_tz` (the organizer's own), else New York. A typed timezone that isn't real
    is refused, never replaced."""
    if event_phase(ctx, run) in ("finished", "cancelled"):
        return "This event is over; its closing times can't change."
    if ctx.db.approved_slots(run["id"], row["day"]):
        return (f"{day_label(row['day'])} already has approved parties, so its signups can't reopen. "
                "Change a party with Edit composition under its message instead.")
    typed = (timezone or "").strip()
    if typed and not valid_timezone(typed):
        return f"'{typed}' is not a timezone name like Europe/London. Nothing was changed."
    tz = typed or default_tz or ctx.cfg["timezone"]
    try:
        cutoff = parse_local_datetime(new_cutoff, tz, ctx.now())
    except ValueError as e:
        if "doesn't exist" in str(e):
            return f"{e}. Nothing was changed."
        return (f"Type the new closing time as YYYY-MM-DD HH:MM, like 2026-12-31 20:00 (time in {tz}). "
                "You can also use today or tomorrow with a time.")
    first = ctx.db.first_slot_start(run["id"], row["day"])
    if cutoff >= first:
        return (f"The closing time must be before {day_label(row['day'])}'s first party "
                f"({et_msg(first)}).")
    if cutoff <= ctx.now():
        return "That time has already passed. To close a day now use Close this day."
    was_exported = bool(row["exported_utc"])
    with ctx.db.conn:                                    # all of it or nothing
        if run["status"] == "closed":
            ctx.db.set_run_status(run["id"], "open")
        ctx.db.set_cutoff(run["id"], row["day"], cutoff, reset_export=True, planned=True)
        ctx.db.clear_snapshot(run["id"], row["day"])     # the day reopens; a new snapshot is taken at the new cutoff
        ctx.db.log_run(run["id"], actor_id, "change_cutoff", ctx.now(),
                       detail={"day": row["day"], "cutoff": cutoff.isoformat()})
    note = (" It had been exported, so export again after the new closing time; the stored draft for that day stays "
            "until you import a new one." if was_exported else "")
    if row["snapshot_utc"]:
        note += (" The signups saved when the day closed were dropped; they are saved again at the new closing "
                 "time.")
    return f"Signups for {day_label(row['day'])} now close {et_msg(cutoff)}." + note


def edit_details(ctx, run, name, party_size, actor_id=None):
    """Rename the event and/or change an availability event's group size. Returns (ok, text)."""
    name = (name or "").strip()
    if not name or len(name) > MAX_NAME:
        return False, f"The name must be 1 to {MAX_NAME} characters."
    other = ctx.db.get_run(run["guild_id"], name)
    if other is not None and other["id"] != run["id"]:
        return False, f"There is already an event called **{other['name']}**."
    size = run["party_size"]
    if run["mode"] == "availability":
        text = (party_size or "").strip()
        if text:
            if not text.isdigit() or not 1 <= int(text) <= events.MAX_PARTY_SIZE:
                return False, f"The group size must be a whole number from 1 to {events.MAX_PARTY_SIZE}."
            size = int(text)
    try:
        ctx.db.update_run_details(run["id"], name, size)
    except DuplicateRun:
        return False, f"There is already an event called **{name}**."
    ctx.db.log_run(run["id"], actor_id, "edit_details", ctx.now(),
                   detail={"name": name, "party_size": size} if size != run["party_size"] else {"name": name})
    return True, "Saved."


def parse_added_days(text):
    """'2026-11-09 to 2026-11-11, 2026-11-14' -> sorted unique ISO dates. Raises ValueError with a reason."""
    found = set()
    for part in re.split(r"[,;\n]+", text or ""):
        if not part.strip():
            continue
        first, last = event_form.parse_range(part)
        if (last - first).days > 60:
            raise ValueError("That range is too long.")
        found.update((first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1))
    return sorted(found)


def change_days(ctx, run, add_text, remove, actor_id=None):
    """Add days (new days copy the time window of the event's first day and get the default cutoff) and/or remove
    days (refused for a day that was exported or has parties). Returns (ok, text)."""
    if event_phase(ctx, run) in ("finished", "cancelled"):
        return False, f"**{run['name']}** is over, so its days can't change any more."
    try:
        added = parse_added_days(add_text)
    except ValueError as e:
        return False, f"Add days: {e or 'use YYYY-MM-DD, like 2026-12-28, or 2026-12-28 to 2026-12-30, separated by commas.'}"
    current = [r["day"] for r in ctx.db.run_days(run["id"])]
    added = [d for d in added if d not in current]
    remove = [d for d in remove if d in current]
    if not added and not remove:
        return False, "Nothing to change: no new days, and no days picked to remove."
    for day in remove:
        why = ctx.db.day_blockers(run["id"], day)
        if why:
            return False, f"{day_label(day)} cannot be removed: {' and '.join(why)}. Nothing was changed."
    remaining = [d for d in current if d not in remove]
    if not remaining and not added:
        return False, "An event needs at least one day. Delete the event instead."
    if len(remaining) + len(added) > ctx.cfg["max_run_days"]:
        return False, f"An event can have at most {ctx.cfg['max_run_days']} days. Nothing was changed."
    spec = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    plan = None
    if added:
        template = {k: v for k, v in (spec["days"][0] if spec.get("days") else {}).items()
                    if k in ("first_start", "last_start", "slot_minutes")}
        new_spec = {k: v for k, v in spec.items() if k not in ("days", "announce")}
        new_spec.update(template, days=[{"date": d} for d in added])
        plan, errors = events.resolve(new_spec, ctx.cfg, ctx.grid, ctx.db, ctx.now(), stored=True)
        if errors:
            return False, "Could not add those days:\n" + "\n".join(f"• {e}" for e in errors[:6])
    dropped = ctx.db.remove_days(run["id"], remove) if remove else 0
    if plan:
        ctx.db.add_days(run["id"], plan.slots, plan.cutoffs)
    if run["spec"]:                                   # keep the stored spec in step with the days
        kept = [d for d in spec.get("days", []) if d.get("date") in remaining or d.get("date") not in current]
        spec["days"] = sorted(kept + (plan.spec["days"] if plan else []), key=lambda d: d["date"])
        ctx.db.set_spec(run["id"], spec)
    ctx.db.log_run(run["id"], actor_id, "change_days", ctx.now(), detail={"added": added, "removed": remove})
    bits = []
    if added:
        bits.append(f"added {len(added)} day(s)")
    if remove:
        bits.append(f"removed {len(remove)} day(s)" + (f" and dropped {dropped} signed-up slot(s)" if dropped else ""))
    note = ""
    if added and run["status"] == "closed":
        note = (" The event is closed: Reopen event (or change one of the new days' closing times) to take signups "
                "for them.")
    return True, "Done: " + " and ".join(bits) + "." + note


def delete_event(ctx, run):
    name = run["name"]
    ctx.db.delete_run(run["id"])
    return (f"**{name}** was deleted. Its announcement and any party threads in Discord are still there; "
            "delete them by hand if you want them gone.")


# ---------------------------------------------------------------- the panel

def render(ctx, run, selected, notice=""):
    kind = (f"availability only, groups of {run['party_size']}" if run["mode"] == "availability"
            else (ctx.db.fight(run["fight_id"]) or {"name": "?"})["name"])
    lines = [f"**{run['name']}** · {status_label(run['status'])} · {kind}"]
    if run["open_at_utc"]:
        lines.append(f"Opens by itself {et_msg(parse_iso(run['open_at_utc']))}.")
    if run["announce_message_id"]:
        lines.append("Announced.")
    rows = ctx.db.run_days(run["id"])
    tail = ["", notice] if notice else []
    for tagged in (True, False):                     # a long event drops the your-time tags before the notice is cut
        days = [f"{'▶ ' if row['day'] == selected else '• '}{day_label(row['day'])}: {_day_state(ctx, run, row, tagged)}"
                for row in rows]
        text = "\n".join(lines + days + tail)
        if len(text) <= 1990:
            return text
    return text[:1990]


def _day_state(ctx, run, row, tagged=True):
    state = day_state(ctx, run, row)
    cutoff = et_msg(cutoff_of(row)) if tagged else et_dated(cutoff_of(row))
    return {"open": f"open, closes {cutoff}", "draft": f"not open yet, would close {cutoff}",
            "closed": f"closed {cutoff}", "exported": f"exported (closed {cutoff})"}[state]


class RunEditView(discord.ui.View):
    def __init__(self, ctx, run_id, user_id):
        super().__init__(timeout=900)
        self.ctx, self.run_id, self.user_id = ctx, run_id, user_id
        self.notice = ""
        rows = ctx.db.run_days(run_id)
        run = ctx.db.run(run_id)
        self.day = next((r["day"] for r in rows if day_state(ctx, run, r) == "open"), rows[0]["day"])
        self.day_select = discord.ui.Select(placeholder="Pick a day", row=0, min_values=1, max_values=1,
                                            options=[discord.SelectOption(label=day_label(r["day"]), value=r["day"])
                                                     for r in rows[:25]])
        self.day_select.callback = self.day_picked
        self.toggle = discord.ui.Button(label="Open event", style=discord.ButtonStyle.success, row=1)
        self.toggle.callback = self.toggle_event
        self.close_day_button = discord.ui.Button(label="Close this day now", style=discord.ButtonStyle.danger, row=1)
        self.close_day_button.callback = self.close_this_day
        self.reopen_day_button = discord.ui.Button(label="Reopen this day", style=discord.ButtonStyle.success, row=1)
        self.reopen_day_button.callback = self.reopen_this_day
        self.cutoff_button = discord.ui.Button(label="Change closing time", style=discord.ButtonStyle.secondary, row=2)
        self.cutoff_button.callback = self.change_cutoff
        self.details_button = discord.ui.Button(label="Edit details", style=discord.ButtonStyle.secondary, row=2)
        self.details_button.callback = self.edit_details_modal
        self.days_button = discord.ui.Button(label="Change days", style=discord.ButtonStyle.secondary, row=2)
        self.days_button.callback = self.change_days_modal
        self.cancel_button = discord.ui.Button(label="Cancel event", style=discord.ButtonStyle.danger, row=3)
        self.cancel_button.callback = self.ask_cancel
        self.grid_button = discord.ui.Button(label="Live grid", style=discord.ButtonStyle.secondary, row=3)
        self.grid_button.callback = self.live_grid
        self.tz_button = discord.ui.Button(label="🕒 Your timezone", style=discord.ButtonStyle.secondary, row=3)
        self.tz_button.callback = self.pick_timezone
        bare = self.run["mode"] == "availability"      # no cutoffs: nothing to close, reopen or move per day
        for item in (self.day_select, self.toggle, *(() if bare else (self.close_day_button, self.reopen_day_button,
                                                                      self.cutoff_button)),
                     self.days_button, self.details_button, self.cancel_button, *((self.grid_button,) if bare else ()),
                     self.tz_button):
            self.add_item(item)
        self.sync()

    @property
    def run(self):
        return self.ctx.db.run(self.run_id)

    def row(self):
        return self.ctx.db.run_day(self.run_id, self.day)

    def refresh_days(self):
        """Rebuild the day dropdown after days were added or removed."""
        rows = self.ctx.db.run_days(self.run_id)
        self.day_select.options = [discord.SelectOption(label=day_label(r["day"]), value=r["day"]) for r in rows[:25]]

    def sync(self):
        run, ctx = self.run, self.ctx
        for opt in self.day_select.options:
            opt.default = opt.value == self.day
            row = ctx.db.run_day(self.run_id, opt.value)
            opt.description = _day_state_plain(ctx, run, row, user_tz(ctx, self.user_id, run["guild_id"]))
        status, phase = run["status"], event_phase(ctx, run)
        undoable = cancel_undoable(ctx, run)
        self.toggle.label = {"draft": "Open event", "open": "Close event", "closed": "Reopen event",
                             "finished": "Event finished",
                             "cancelled": "Undo cancel" if undoable else "Event cancelled"}[phase]
        self.toggle.style = (discord.ButtonStyle.danger if phase == "open" else discord.ButtonStyle.success)
        self.toggle.disabled = phase == "finished" or (phase == "cancelled" and not undoable)
        self.cancel_button.disabled = phase not in ("open", "closed")
        self.close_day_button.disabled = not (status == "open" and day_state(ctx, run, self.row()) == "open")
        self.reopen_day_button.disabled = not can_reopen_day(ctx, run, self.row())
        self.grid_button.label = "Stop live grid" if run["grid_message_id"] else "Live grid"

    def text(self):
        return render(self.ctx, self.run, self.day, self.notice)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This panel is not yours. Use /run edit.", ephemeral=True)
            return False
        rows = self.ctx.db.run_days(self.run_id) if self.run else []
        if not rows:                                   # deleted from another panel while this one stayed open
            await interaction.response.edit_message(content="This event no longer exists.", view=None)
            self.stop()
            return False
        if self.day not in {r["day"] for r in rows}:   # its day was removed meanwhile
            self.day = rows[0]["day"]
            self.refresh_days()
        return True

    async def redraw(self, interaction, notice=""):
        self.notice = notice
        self.sync()
        await interaction.response.edit_message(content=self.text(), view=self)
        await handlers.refresh_card_safely(self.ctx, self.run)      # whatever changed, the announcement follows

    async def pick_timezone(self, interaction):
        from .panel import organizer_timezone_picker
        await organizer_timezone_picker(self.ctx, interaction, self.redraw)

    async def day_picked(self, interaction):
        self.day = self.day_select.values[0]
        await self.redraw(interaction)

    async def toggle_event(self, interaction):
        run = self.run
        if run["status"] == "draft":
            await interaction.response.defer()                    # posting the announcement can take a moment
            _, text = await open_event(self.ctx, run, interaction.user.id)
            self.notice = text
            self.sync()
            return await interaction.edit_original_response(content=self.text(), view=self)
        if event_phase(self.ctx, run) == "closed":
            return await self.redraw(interaction, reopen_event(self.ctx, run, interaction.user.id))
        if event_phase(self.ctx, run) == "cancelled":
            return await self.redraw(interaction, undo_cancel(self.ctx, run, interaction.user.id)[1])
        uid = interaction.user.id
        await self.confirm(interaction, f"Close **{run['name']}** for every day now? Signups stop at once; you can "
                                        "reopen it from this panel while its days are before their planned closing times.",
                           "Yes, close it", lambda ctx, r: close_event(ctx, r, uid))

    async def close_this_day(self, interaction):
        day, uid = self.day, interaction.user.id
        await self.confirm(interaction, f"Close {day_label(day)} now? Signups for it stop at once; Reopen this day "
                                        "brings it back before its planned closing time.",
                           "Yes, close the day", lambda ctx, r: close_day(ctx, r, ctx.db.run_day(r["id"], day), uid))

    async def reopen_this_day(self, interaction):
        await self.redraw(interaction, reopen_day(self.ctx, self.run, self.row(), interaction.user.id))

    async def confirm(self, interaction, text, yes_label, action):
        view = ConfirmView(self, text, yes_label, action)
        await interaction.response.edit_message(content=text, view=view)

    async def change_cutoff(self, interaction):
        await interaction.response.send_modal(CutoffModal(self))

    async def edit_details_modal(self, interaction):
        await interaction.response.send_modal(DetailsModal(self))

    async def change_days_modal(self, interaction):
        await interaction.response.send_modal(DaysModal(self))

    async def live_grid(self, interaction):
        """Availability events: post a live grid card in a channel, or stop the one that is posted."""
        from . import grid_card
        run = self.run
        if run["grid_message_id"]:
            text = await grid_card.stop_live(self.ctx, run)
            return await self.redraw(interaction, text)
        await interaction.response.send_message("Where should the live grid go? It updates itself as people sign up.",
                                                view=GridChannelView(self), ephemeral=True)

    async def ask_cancel(self, interaction):
        run, uid = self.run, interaction.user.id
        await self.confirm(interaction, f"Cancel **{run['name']}**? Days already played stay as they are; every day "
                                        "that hasn't started is cancelled. You can undo it for a short while, then the "
                                        "parties on cancelled days are told in their threads.",
                           "Yes, cancel it", lambda ctx, r: cancel_event(ctx, r, uid)[1])


def _day_state_plain(ctx, run, row, tz_name):
    """Plain text for a dropdown, in the organizer's own timezone (Discord timestamps do not render there)."""
    state = day_state(ctx, run, row)
    cut = cutoff_of(row)
    local = et_plain(cut, tz_name, dated=True)
    return {"open": f"open, closes {local}", "draft": f"not open yet, closes {local}",
            "closed": f"closed {local}", "exported": f"exported"}[state][:100]


class GridChannelView(discord.ui.View):
    """Pick the channel for an availability event's live grid card."""

    def __init__(self, panel):
        super().__init__(timeout=600)
        self.panel = panel
        self.channel = discord.ui.ChannelSelect(placeholder="Channel for the live grid", min_values=1, max_values=1,
                                                channel_types=[discord.ChannelType.text])
        self.channel.callback = self.picked
        self.add_item(self.channel)

    async def picked(self, interaction):
        from . import grid_card
        run = self.panel.run
        text = await grid_card.post_live(self.panel.ctx, run, self.channel.values[0].id)
        await interaction.response.edit_message(content=text, view=None)


class CutoffModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title=f"Closing time of {day_label(view.day)}"[:45])
        self.owner = view
        ctx = view.ctx
        self.my_tz = user_tz(ctx, view.user_id, view.run["guild_id"])       # the organizer's own clock
        current = cutoff_of(view.row()).astimezone(ZoneInfo(self.my_tz)).strftime("%Y-%m-%d %H:%M")
        self.cutoff = event_form._input("New closing time", current, "2026-12-31 20:00", required=True, max_length=16)
        self.tz = event_form._input("Timezone", "", self.my_tz, max_length=40)
        self.add_item(discord.ui.Label(text="Signups close at", component=self.cutoff,
                                       description="YYYY-MM-DD HH:MM in the timezone below. A later time also reopens a "
                                                   "closed day."))
        self.add_item(discord.ui.Label(text="Timezone", component=self.tz,
                                       description=f"Empty = your timezone, {tz_display(self.my_tz)}. 🕒 Your timezone "
                                                   "changes it."[:100]))

    async def on_submit(self, interaction):
        v = self.owner
        await v.redraw(interaction, move_cutoff(v.ctx, v.run, v.row(), self.cutoff.value, self.tz.value, self.my_tz,
                                                actor_id=interaction.user.id))


class DetailsModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Event details")
        self.owner = view
        run = view.run
        self.name = event_form._input("Name", run["name"], "UWU week 1", required=True, max_length=MAX_NAME)
        self.add_item(discord.ui.Label(text="Name", component=self.name))
        self.size = None
        if run["mode"] == "availability":
            self.size = event_form._input("Group size", str(run["party_size"] or ""), "8", max_length=3)
            self.add_item(discord.ui.Label(text="Group size", component=self.size,
                                           description="How many people make a group."))

    async def on_submit(self, interaction):
        v = self.owner
        ok, text = edit_details(v.ctx, v.run, self.name.value, self.size.value if self.size else None,
                                interaction.user.id)
        await v.redraw(interaction, text if not ok else "Saved.")


class DaysModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Change the days")
        self.owner = view
        ctx = view.ctx
        self.add = event_form._input("Add days", "", "2026-12-28 to 2026-12-30, 2026-12-31", max_length=200)
        rows = ctx.db.run_days(view.run_id)[:25]
        self.remove = discord.ui.Select(
            min_values=0, max_values=len(rows), required=False,
            options=[discord.SelectOption(label=day_label(r["day"]), value=r["day"]) for r in rows])
        self.add_item(discord.ui.Label(text="Add days", component=self.add,
                                       description="YYYY-MM-DD dates or ranges, comma-separated. First day's party "
                                                   "times, usual closing time."))
        self.add_item(discord.ui.Label(text="Remove days", component=self.remove,
                                       description="Not possible for a day that was exported or has parties."))

    async def on_submit(self, interaction):
        v = self.owner
        ok, text = change_days(v.ctx, v.run, self.add.value, list(self.remove.values), actor_id=interaction.user.id)
        if ok:
            rows = v.ctx.db.run_days(v.run_id)
            if v.day not in {r["day"] for r in rows}:
                v.day = rows[0]["day"]
            v.refresh_days()
        await v.redraw(interaction, text)


class ConfirmView(discord.ui.View):
    """A step of its own before something an organizer could regret: `action(ctx, run) -> text` runs on yes."""

    def __init__(self, owner, text, yes_label, action):
        super().__init__(timeout=300)
        self.owner, self._text, self.action = owner, text, action
        yes = discord.ui.Button(label=yes_label, style=discord.ButtonStyle.danger)
        yes.callback = self.confirm
        no = discord.ui.Button(label="Go back", style=discord.ButtonStyle.secondary)
        no.callback = self.cancel
        self.add_item(yes)
        self.add_item(no)

    def text(self):
        return self._text

    async def interaction_check(self, interaction):
        return await self.owner.interaction_check(interaction)

    async def confirm(self, interaction):
        self.stop()
        await self.owner.redraw(interaction, self.action(self.owner.ctx, self.owner.run))

    async def cancel(self, interaction):
        self.stop()
        await self.owner.redraw(interaction)


class ConfirmDeleteView(discord.ui.View):
    """Deleting is permanent, so it is its own step."""

    def __init__(self, owner):
        super().__init__(timeout=300)
        self.owner = owner
        yes = discord.ui.Button(label="Yes, delete it", style=discord.ButtonStyle.danger)
        yes.callback = self.confirm
        no = discord.ui.Button(label="Keep it", style=discord.ButtonStyle.secondary)
        no.callback = self.cancel
        self.add_item(yes)
        self.add_item(no)

    def text(self):
        ctx, run = self.owner.ctx, self.owner.run
        players, parties = ctx.db.run_counts(run["id"])
        return (f"Delete **{run['name']}** for good? This removes its {len(ctx.db.run_days(run['id']))} days, "
                f"{players} signed-up players' signups and {parties} parties, including those parties' ratings and "
                "feedback. It cannot be undone.")

    async def interaction_check(self, interaction):
        return await self.owner.interaction_check(interaction)

    async def confirm(self, interaction):
        text = delete_event(self.owner.ctx, self.owner.run)
        self.stop()
        self.owner.stop()
        await interaction.response.edit_message(content=text, view=None)

    async def cancel(self, interaction):
        self.stop()
        await self.owner.redraw(interaction)


async def debug_delete(ctx, interaction, name):
    """/debug delete_event: delete an event for good (testing only), after the same confirm step as before."""
    if not await handlers.require_organizer(ctx, interaction):
        return
    run = ctx.db.get_run(interaction.guild_id, name)
    if run is None:
        return await handlers.say(interaction, f"No run called '{name}' in this server.")
    owner = RunEditView(ctx, run["id"], interaction.user.id)
    confirm = ConfirmDeleteView(owner)
    await interaction.response.send_message(confirm.text(), view=confirm, ephemeral=True)


# ---------------------------------------------------------------- /run edit

async def start(ctx, interaction, name=None):
    if not await handlers.require_organizer(ctx, interaction):
        return
    if not name:
        live = organizer_runs(ctx, interaction.guild_id)
        if len(live) > 1:
            async def picked(pick_interaction, run):
                view = RunEditView(ctx, run["id"], pick_interaction.user.id)
                await pick_interaction.response.edit_message(content=view.text(), view=view)
            picker = RunPickerView(live, interaction.user.id, picked)
            return await interaction.response.send_message("Several events are live. Which one?", view=picker,
                                                           ephemeral=True)
    run = ctx.db.get_run(interaction.guild_id, name)
    if run is None:
        return await handlers.say(interaction, f"No run called '{name}' in this server." if name
                                  else "There are no runs yet. Use /run create.")
    view = RunEditView(ctx, run["id"], interaction.user.id)
    await interaction.response.send_message(view.text(), view=view, ephemeral=True)
