"""Slash command logic. Each handler takes (ctx, interaction, ...) and replies ephemerally.

Kept free of discord.app_commands decorators so tests can call them with mock interactions.
"""
import io
import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from zoneinfo import available_timezones

import discord

from . import characters as ch
from . import events, openings, run_edit
from . import confirmations as cf
from . import progscore
from .fflogs import FFLogsError
from . import heatmap, no_party
from .config import ROOT, role_label
from .db import DraftConflict, DuplicateRun, parse_iso
from .grid import parse_date, parse_local_datetime
from .services import (et_clock, et_msg, offset_summary, notice_above, day_accepts_signups, event_phase, find_channel, organizer_runs, schedule_runs, snapshot_note, cutoff_of, day_label, day_state, day_summary_lines, limits_text, locked_prog_lines, open_days,
                       profile_text, server_setting, signup_open, tick_lines, tz_named, user_tz, valid_timezone,
                       validate_limits)
from .snapshots import ensure_snapshot, freeze_closed_days
from .solver_io import DraftError, build_signups, fingerprint, import_draft, is_note
from .posting import post_day_parties
from .parties import apply_swap, plan_import
from .views import AvailabilityView, RateListView, RunPickerView, double_booking_lines
from .votes import rateable_parties, slot_end, summary_counts

MAX_DRAFT_BYTES = 2_000_000


# ---------------------------------------------------------------- small helpers

async def say(interaction, text, **kwargs):
    """Reply once, or follow up if the interaction was already answered or deferred."""
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


def is_organizer(ctx, user):
    """Manage Server / Administrator, or the configured organizer role."""
    perms = getattr(user, "guild_permissions", None)
    if perms is not None and (getattr(perms, "manage_guild", False) or getattr(perms, "administrator", False)):
        return True
    guild_id = getattr(getattr(user, "guild", None), "id", None)
    role_id = server_setting(ctx, guild_id, "organizer_role_id") if guild_id else None
    return bool(role_id) and any(getattr(r, "id", None) == int(role_id) for r in getattr(user, "roles", []))


def role_helper_ids(ctx, run):
    """Ids of everyone holding the fight's helper role in the run's server (empty when none is set or the bot cannot
    read role members, see the Server Members Intent in the README)."""
    role_id = ctx.db.helper_role(run["fight_id"], run["guild_id"])
    if role_id is None or ctx.role_members is None:
        return set()
    return {str(d) for d in (ctx.role_members(run["guild_id"], role_id) or ())}


def export_role_helpers(ctx, run, day):
    """The helper-role holders the day's export used, else (never exported this way) the live ones."""
    row = ctx.db.run_day(run["id"], day) if day else None
    if row is not None and row["export_role_helpers"] is not None:
        return set(json.loads(row["export_role_helpers"]))
    return role_helper_ids(ctx, run)


async def require_organizer(ctx, interaction):
    if is_organizer(ctx, interaction.user):
        return True
    await say(interaction, "Only organizers can use this command.")
    return False


async def find_run(ctx, interaction, name=None):
    """The run named `name`. Without a name: the newest run, unless several runs are live (draft or open) at
    once, because guessing which event an organizer means could change the wrong one."""
    if not name:
        live = organizer_runs(ctx, interaction.guild_id)
        if len(live) > 1:
            names = ", ".join(f"**{r['name']}** ({event_phase(ctx, r)})" for r in live[:10])
            await say(interaction, f"Several events are live: {names}. Give the event's name in the `name` option.")
            return None
    run = ctx.db.get_run(interaction.guild_id, name)
    if run is None:
        await say(interaction, f"No run called '{name}' in this server." if name else "There are no runs yet. Use /run create.")
    return run


async def roles_only(ctx, interaction, run):
    """False (after telling the organizer) for an availability-only event: it has no roles, solver, drafts or parties."""
    if run["mode"] == "availability":
        await say(interaction, f"**{run['name']}** only collects availability (no roles, drafts or parties). "
                               "Use /run status to see who can make which slot.")
        return False
    return True


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "run"


# ---------------------------------------------------------------- /run

DAY_HINT = "Days look like YYYY-MM-DD, for example 2026-12-31."


def parse_day(text):
    """'2026-11-02' (or today/tomorrow/yesterday) -> '2026-11-02'. Raises ValueError."""
    return parse_date(text).isoformat()


async def find_day(ctx, interaction, run, day):
    """The run_days row for `day`, or None after telling the organizer what went wrong."""
    try:
        key = parse_day(day)
    except ValueError:
        await say(interaction, DAY_HINT)
        return None
    row = ctx.db.run_day(run["id"], key)
    if row is None:
        days = ", ".join(d["day"] for d in ctx.db.run_days(run["id"]))
        await say(interaction, f"{key} is not a day of **{run['name']}**. Its days: {days}.")
    return row


MAX_SPEC_BYTES = 100_000


async def submit_event(ctx, interaction, spec):
    """Check an event spec and create the run (a draft). The one way events are created: the guided form and
    an attached JSON file both end here. Returns True when the run was created; the reply says what happened."""
    plan, errors = events.resolve(spec, ctx.cfg, ctx.grid, ctx.db, ctx.now())
    if plan is None:
        await say(interaction, "I could not create the event:\n" + "\n".join(f"• {e}" for e in errors[:15]))
        return False
    try:
        ctx.db.create_run(guild_id=interaction.guild_id, name=plan.name, fight_id=plan.fight["id"],
                          start_date=plan.days[0].day, end_date=plan.days[-1].day, cutoffs=plan.cutoffs,
                          slots=plan.slots, created_by=interaction.user.id, now=ctx.now(), spec=plan.spec,
                          open_at=plan.open_at_utc, mode=plan.mode, party_size=plan.party_size)
    except DuplicateRun:
        await say(interaction, f"A run called '{plan.name}' already exists here.")
        return False
    lines = ["Created the event. It is not open yet.",
             events.describe(plan, user_tz(ctx, interaction.user.id, interaction.guild_id), budget=1600)]
    if plan.open_at_utc is None:
        lines.append("Use /run edit to open it for signups.")
    reminder = server_setting(ctx, interaction.guild_id, "reminder_channel_id")
    if not reminder:
        lines.append("⚠ No reminder channel is set (use /settings set), "
                     "so the bot will not remind organizers to run /draft export after each day closes.")
    elif await find_channel(ctx, reminder) is None:
        lines.append("⚠ The reminder channel was deleted or I cannot see it, so the bot cannot remind organizers to "
                     "run /draft export. Set it again with /settings set.")
    await say(interaction, "\n".join(lines)[:1990])
    return True


async def run_create(ctx, interaction, spec_file=None):
    """Organizers: with a JSON file, create the event from it; without, start the guided form."""
    if not await require_organizer(ctx, interaction):
        return
    if spec_file is None:
        from . import event_form
        return await event_form.start(ctx, interaction)
    if spec_file.size > MAX_SPEC_BYTES:
        return await say(interaction, "That file is too big to be an event spec.")
    try:
        spec = json.loads((await spec_file.read()).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return await say(interaction, "That file is not valid JSON. /run spec shows the format; it is also in the README.")
    await submit_event(ctx, interaction, spec)


async def run_spec(ctx, interaction, name=None):
    """Organizers: an event's JSON spec as a file, to edit and use with /run create, or for the dashboard."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    spec = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    file = discord.File(io.BytesIO(json.dumps(spec, indent=2, ensure_ascii=False).encode("utf-8")),
                        filename=f"{slug(run['name'])}.event.json")
    await say(interaction, f"The spec of **{run['name']}**. Change the name, then upload it with /run create.", file=file)


async def run_open(ctx, interaction, name=None):
    """Plain entry point for opening an event (the /run edit panel calls run_edit.open_event directly)."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    await interaction.response.defer(ephemeral=True)             # posting the announcement can take a moment
    _, text = await run_edit.open_event(ctx, run, interaction.user.id)
    await say(interaction, text)


NO_CUTOFF_DAYS = ("Availability events have no closing time: each slot stays open until it starts, so there is no day to "
                  "close or move. Close the whole event, or change its days in /run edit.")


async def run_close(ctx, interaction, name=None, day=None):
    """Plain entry point: close one day now, or the whole event."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    if day:
        if run["mode"] == "availability":
            return await say(interaction, NO_CUTOFF_DAYS)
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        await say(interaction, run_edit.close_day(ctx, run, row, interaction.user.id))
        return await refresh_card_safely(ctx, run)
    await say(interaction, run_edit.close_event(ctx, run, interaction.user.id))
    await refresh_card_safely(ctx, run)


async def run_extend(ctx, interaction, day, new_cutoff, name=None, timezone=None):
    """Plain entry point: move one day's cutoff (also reopens a day that already closed)."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    if run["mode"] == "availability":
        return await say(interaction, NO_CUTOFF_DAYS)
    row = await find_day(ctx, interaction, run, day)
    if row is None:
        return
    await say(interaction, run_edit.move_cutoff(ctx, run, row, new_cutoff, timezone,
                                                user_tz(ctx, interaction.user.id, interaction.guild_id),
                                                actor_id=interaction.user.id))
    await refresh_card_safely(ctx, run)


LOG_WORDS = {"open": "opened the event", "close": "closed the event", "auto_close": "closed the event (its last slot ended)",
             "reopen": "reopened the event", "close_day": "closed {day}", "reopen_day": "reopened {day}",
             "change_cutoff": "moved {day}'s closing time", "change_days": "changed the days",
             "cancel": "cancelled the event", "undo_cancel": "took the cancel back",
             "edit_details": "edited the details"}


def run_log_lines(ctx, run):
    """The event's last few changes, newest first: '<time> — <who> <what>'."""
    lines = []
    for e in ctx.db.run_log(run["id"]):
        detail = e["detail"] or {}
        words = LOG_WORDS.get(e["action"], e["action"]).format(day=day_label(detail["day"]) if detail.get("day") else "a day")
        who = f"<@{e['actor_id']}>" if e["actor_id"] else "the bot"
        lines.append(f"{discord.utils.format_dt(parse_iso(e['at_utc']), 'f')} — {who} {words}")
    return lines


async def run_status(ctx, interaction, name=None, day=None):
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    key = None
    if day:
        try:
            key = parse_day(day)
        except ValueError:
            return await say(interaction, DAY_HINT)
    if run["mode"] == "availability" and key is None:          # the grid card, in the organizer's own timezone
        from . import grid_card
        tz_name = user_tz(ctx, interaction.user.id, run["guild_id"])
        await say(interaction, None, embed=grid_card.render(ctx, run, tz_name),
                  view=grid_card.GridView(ctx, run, interaction.user.id, tz_name))
        log_lines = run_log_lines(ctx, run)
        if log_lines:
            await interaction.followup.send("\n".join(["**Recent changes:**", *log_lines]), ephemeral=True)
        return
    _ensure_snapshots(ctx, run, key)
    first, *rest = heatmap.render(ctx.db, run, ctx.cfg, key, preface=day_summary_lines(ctx, run, key),
                                  tz=user_tz(ctx, interaction.user.id, interaction.guild_id))
    log_lines = run_log_lines(ctx, run)
    if log_lines:
        rest.append("\n".join(["**Recent changes:**", *log_lines]))
    await say(interaction, first)
    for msg in rest:
        await interaction.followup.send(msg, ephemeral=True)


# ---------------------------------------------------------------- player commands

def signup_runs(ctx, guild_id):
    """The events players can sign up for now: open, with at least one day still taking signups."""
    return [r for r in ctx.db.open_runs(guild_id) if open_days(ctx, r)]


async def choose_run(ctx, interaction, proceed):
    """Run `proceed(interaction, run)` for the event the player means: the only one open, or the one they pick
    when several are open at once. Tells the player when none is open."""
    runs = signup_runs(ctx, interaction.guild_id)
    if not runs:
        stale = ctx.db.open_runs(interaction.guild_id)
        if stale:
            return await say(interaction, signup_open(ctx, stale[0])[1])
        return await say(interaction, "No run is open for signups right now.")
    if len(runs) == 1:
        return await proceed(interaction, runs[0])

    async def picked(pick_interaction, run):
        try:
            await interaction.edit_original_response(content=f"You picked **{run['name']}**.", view=None)
        except discord.HTTPException:
            pass
        await proceed(pick_interaction, run)
    view = RunPickerView(runs, interaction.user.id, picked)
    await interaction.response.send_message("Several events are open. Which one is this about?", view=view,
                                            ephemeral=True)


async def availability(ctx, interaction, timezone=None, run_id=None):
    if timezone is not None:
        timezone = timezone.strip()
        if not valid_timezone(timezone):
            return await say(interaction, f"'{timezone}' is not a timezone name. Pick one from the list, like "
                                          "Europe/London or America/Chicago.")

    async def proceed(it, run):
        from .panel import FIRST_TZ_QUESTION, TimezoneView, needs_tz_question
        ok, why = signup_open(ctx, run)
        if not ok:
            return await say(it, why)
        ask = not timezone and needs_tz_question(ctx, it.user.id)
        ctx.db.upsert_player(it.user.id, it.user.display_name, tz=timezone, now=ctx.now())
        if timezone:
            ctx.db.mark_tz_asked(it.user.id, ctx.now())
        if ask:                                              # first signup: their clock first, then the signup

            async def then(answer, notice):
                view = AvailabilityView(ctx, ctx.db.run(run["id"]), answer.user.id, answer.user.display_name)
                await answer.response.edit_message(content=notice_above(notice, view.render()), view=view)
            await it.response.send_message(FIRST_TZ_QUESTION, ephemeral=True,
                                           view=TimezoneView(ctx, it.user.id, it.guild_id, then=then))
        else:
            view = AvailabilityView(ctx, run, it.user.id, it.user.display_name)
            await it.response.send_message(view.render(), view=view, ephemeral=True)
        if run["mode"] != "availability":                    # their FFLogs prog is used: stale data gets looked at again
            try:
                from .prog_check import queue_rechecks
                queue_rechecks(ctx, it.user.id, ctx.db.fight(run["fight_id"]), source="signup")
            except Exception:                                # never in the way of signing up
                logging.getLogger("raidbot").exception("queueing an FFLogs recheck at signup failed")
        if timezone:
            tz = user_tz(ctx, it.user.id, it.guild_id)
            await it.followup.send(f"🕒 Saved: your timezone is {tz_named(tz)}. Slots show in ET with your time "
                                   "under each.", ephemeral=True)
    if run_id is not None:                                   # from an event's own announcement: no picker
        run = ctx.db.run(run_id)
        return await (proceed(interaction, run) if run else say(interaction, "This event is gone."))
    if timezone and not signup_runs(ctx, interaction.guild_id):     # nothing to sign up for: still keep the clock
        ctx.db.upsert_player(interaction.user.id, interaction.user.display_name, tz=timezone, now=ctx.now())
        ctx.db.mark_tz_asked(interaction.user.id, ctx.now())
        return await say(interaction, f"🕒 Saved: your timezone is {tz_named(timezone)}. "
                                      "No run is open for signups right now.")
    await choose_run(ctx, interaction, proceed)


async def limits(ctx, interaction, max_per_day=None, max_per_run=None, drop_checkpoints=None):
    async def proceed(it, run):
        await _limits_for(ctx, it, run, max_per_day, max_per_run, drop_checkpoints)
    await choose_run(ctx, interaction, proceed)


async def _limits_for(ctx, interaction, run, max_per_day, max_per_run, drop_checkpoints):
    if run["mode"] == "availability":
        return await say(interaction, f"**{run['name']}** only collects availability: there are no limits to set.")
    changing = any(v is not None for v in (max_per_day, max_per_run, drop_checkpoints))
    if changing:
        ok, why = signup_open(ctx, run)
        if not ok:
            return await say(interaction, why)
        cur = ctx.db.get_limits(run["id"], interaction.user.id, ctx.cfg)
        err = validate_limits(max_per_day, max_per_run, drop_checkpoints, len(ctx.db.checkpoints(run["fight_id"])))
        if not err and max_per_day is not None and max_per_run is None and cur["max_per_run"] < max_per_day:
            err = "Max per day cannot be larger than your max per run."
        if not err and max_per_run is not None and max_per_day is None and max_per_run < cur["max_per_day"]:
            err = "Max per run cannot be smaller than your max per day."
        if err:
            return await say(interaction, err)
        freeze_closed_days(ctx)
        ctx.db.upsert_player(interaction.user.id, interaction.user.display_name, now=ctx.now())
        ctx.db.set_limits(run["id"], interaction.user.id, ctx.cfg, max_per_day=max_per_day,
                          max_per_run=max_per_run, drop_checkpoints=drop_checkpoints)
    lim = ctx.db.get_limits(run["id"], interaction.user.id, ctx.cfg)
    note = " (defaults until you change them)" if lim["is_default"] else ""
    saved = snapshot_note(ctx, run, interaction.user.id) if changing else ""
    await say(interaction, f"**{run['name']}**\n{limits_text(lim)}{note}" + (f"\nℹ {saved}" if saved else ""))


PHASE_WORDS = {"draft": "not open yet", "open": "signups open", "closed": "signups closed", "finished": "finished",
               "cancelled": "cancelled"}


def _cut(text, limit=1024):
    """Shorten a field value at a comma, ending in '…', so a slot time is never cut in half."""
    if len(text) <= limit:
        return text
    head = text[:limit - 2]
    return head[:head.rfind(",")] + " …" if "," in head else head + "…"


def _day_word(ctx, run, row):
    if row["cancelled_utc"]:
        return "cancelled"
    drafts, approved = ctx.db.day_party_counts(run["id"], row["day"])
    if approved:
        return "parties posted"
    if drafts:
        return "a draft is with the organizers"
    if day_accepts_signups(ctx, run, row):
        return f"closes {discord.utils.format_dt(cutoff_of(row), 'R')}"
    return "closed"


def schedule_card(ctx, run, uid):
    """One event in /myschedule: its phase, the player's profile and warnings, then one field per day they ticked
    or play (their party first, then their ticked slots). Party times read ET with each viewer's own time; ticked
    slots read ET, and the description says once how the player's clock differs."""
    from .openings import ANNOUNCE_COLOR
    keys = ctx.db.ticked_keys(run["id"], uid)
    start = {s["slot_key"]: parse_iso(s["start_utc"]) for s in ctx.db.run_slots(run["id"])}
    mine = ctx.db.player_parties(run["id"], uid)
    if run["mode"] == "availability":
        lines = ["availability only: just the slots you can play"]
    else:
        lines = [profile_text(ctx, run, uid), *locked_prog_lines(ctx, run, uid)]
    lines += double_booking_lines(ctx.db.double_bookings(run["id"], uid, ctx.now()))
    if not keys and not mine:
        lines.append("You haven't ticked any slots in this event.")
    days_shown = sorted({k[:10] for k in keys if k in start} | {p["slot_key"][:10] for p in mine})
    offset = offset_summary([(day_label(d), min(v for k, v in start.items() if k[:10] == d)) for d in days_shown
                             if any(k[:10] == d for k in start)], user_tz(ctx, uid, run["guild_id"]))
    if offset:
        lines.append(f"Times are ET; {offset}.")
    card = discord.Embed(title=f"{run['name']} · {PHASE_WORDS[event_phase(ctx, run)]}"[:256],
                         description="\n".join(lines)[:4000], color=ANNOUNCE_COLOR)
    for row in ctx.db.run_days(run["id"]):
        day = row["day"]
        ticked = [k for k in keys if k[:10] == day and k in start]
        parties = [p for p in mine if p["slot_key"][:10] == day]
        if not ticked and not parties:
            continue
        value = []
        for p in parties:
            char = ctx.db.chosen_character(run["id"], day, uid)
            thread = ctx.db.party_thread_id(p)
            value.append(f"✅ {et_msg(parse_iso(p['start_utc']), dated=False)} as {role_label(p['role'])}"
                         + (f" ({ch.label(char)})" if char else "") + (f" · <#{thread}>" if thread else ""))
        why = None if parties else no_party.schedule_line(ctx.db, run, row, uid, sum(ctx.cfg["party"].values()))
        if why:
            value.append(why)
        if ticked:
            value.append(_cut("ticked " + ", ".join(et_clock(start[k]) for k in ticked),
                              1024 - sum(len(v) + 1 for v in value)))
        if len(card.fields) < 25:
            card.add_field(name=f"📅 {day_label(day)} · {_day_word(ctx, run, row)}", value="\n".join(value)[:1024],
                           inline=False)
    return card


def _fit_card(card, limit):
    """Drop a card's last days until it fits in `limit` characters, and say how many were left out."""
    dropped = 0
    while len(card) > limit - 60 and len(card.fields) > 1:
        card.remove_field(len(card.fields) - 1)
        dropped += 1
    if dropped:
        card.set_footer(text=f"+{dropped} more days: open /availability to see them all.")


async def myschedule(ctx, interaction, run_id=None):
    """Every open or closed event (several can run at once), else the newest run; one card each. With `run_id`
    (an announcement's My schedule button) only that event."""
    runs = [r for r in [ctx.db.run(run_id)] if r] if run_id is not None else schedule_runs(ctx, interaction.guild_id,
                                                                                         uid=interaction.user.id)
    if not runs:
        return await say(interaction, "There are no runs yet.")
    uid = interaction.user.id
    if not any(ctx.db.ticked_keys(r["id"], uid) or ctx.db.player_parties(r["id"], uid) for r in runs):
        return await say(interaction, "You haven't signed up for anything yet.")
    cards, total = [], 0
    for run in runs:
        card = schedule_card(ctx, run, uid)
        if not cards:
            _fit_card(card, 5800)                           # the first card always shows, trimmed if it must be
        if len(cards) == 10 or total + len(card) > 5800:    # Discord: 10 cards and 6000 characters per message
            break
        cards.append(card)
        total += len(card)
    left = [r["name"] for r in runs[len(cards):]]
    await say(interaction, f"+{len(left)} more: " + ", ".join(left) if left else None, embeds=cards)


# ---------------------------------------------------------------- /draft

def _ensure_snapshots(ctx, run, only_day=None):
    """Take the lazy snapshot for closed days that the once-a-minute loop has not reached yet."""
    for row in ctx.db.run_days(run["id"]):
        if only_day is None or row["day"] == only_day:
            ensure_snapshot(ctx, run, row["day"])


def _split_warnings(warnings):
    """(notes about the export such as a late snapshot, players left out)."""
    return [w for w in warnings if is_note(w)], [w for w in warnings if not is_note(w)]


def _cancelled(ctx, run, day_key):
    """The refusal for a day that was cancelled, else ''."""
    row = ctx.db.run_day(run["id"], day_key) if day_key else None
    return f"{day_label(day_key)} was cancelled." if row is not None and row["cancelled_utc"] else ""


def _next_day_to_export(ctx, run):
    """Earliest closed day that still waits for an export and has someone ready to play."""
    for row in ctx.db.run_days(run["id"]):
        if row["cancelled_utc"]:
            continue
        if day_state(ctx, run, row) == "closed" and heatmap.day_summary(ctx.db, run, ctx.cfg, row["day"])[0]:
            return row
    return None


def export_dir(ctx):
    path = Path(ctx.cfg["export_dir"])
    path = path if path.is_absolute() else ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


async def draft_export(ctx, interaction, name=None, day=None, force=False):
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    picked = ""
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
    else:
        row = _next_day_to_export(ctx, run)
        if row is None:
            lines = ["No closed day is waiting for an export (every closed day is exported or has nobody signed up)."]
            lines += day_summary_lines(ctx, run)
            lines.append("To export a day that is still open use `/draft export day:<day> force:true`.")
            return await say(interaction, "\n".join(lines)[:1990])
        picked = f"No day given, so I picked the earliest closed day not exported yet: {day_label(row['day'])}.\n"
    day_key = row["day"]
    if _cancelled(ctx, run, day_key):
        return await say(interaction, _cancelled(ctx, run, day_key))
    state = day_state(ctx, run, row)
    if state in ("open", "draft") and not force:
        why = ("The run is still a draft." if state == "draft" else
               f"Signups for {day_label(day_key)} are still open until {et_msg(cutoff_of(row))}.")
        return await say(interaction, f"{why} Close that day in `/run edit`, or pass `force:true` to export "
                                      "anyway (the draft goes stale if anyone changes their signup afterwards).")

    _ensure_snapshots(ctx, run)
    role_helpers = role_helper_ids(ctx, run)
    data, warnings = build_signups(ctx.db, run, ctx.cfg, day_key, ctx.now(), role_helpers)
    late, warnings = _split_warnings(warnings)
    if not data["players"]:
        lines = [f"Nobody is ready to play on {day_label(day_key)} (no one ticked slots with roles and prog set), "
                 "so there is nothing to export."]
        lines += [f"⚠ {w}" for w in late]
        if warnings:
            lines.append("Left out:\n" + "\n".join(f"• {w}" for w in warnings[:10]))
        return await say(interaction, "\n".join(lines)[:1990])
    body = json.dumps(data, indent=1).encode()
    out_dir = export_dir(ctx)
    filename = f"{slug(run['name'])}-{day_key}-signups.json"
    (out_dir / filename).write_bytes(body)
    ctx.db.set_export_role_helpers(run["id"], day_key, role_helpers)
    if state != "open":                         # a forced early export must not silence the reminders
        ctx.db.mark_exported(run["id"], day_key, ctx.now())

    lines = [picked + f"Exported **{run['name']}**, {day_label(day_key)}: {len(data['players'])} players, "
             f"{len(data['slots'])} slots, fingerprint `{fingerprint(data)[:12]}`.",
             f"Also saved to {out_dir / filename}.",
             f"Next: `python solve.py {filename} -o draft.json`, then /draft import with draft.json (day:{day_key} if it asks)."]
    if state == "open":
        lines.append("⚠ Signups for that day are still open. Any change after this export makes the draft stale, "
                     "and import will refuse it. Reminders will still come after the day closes.")
    lines += [f"⚠ {w}" for w in late]
    if warnings:
        lines.append("Left out:\n" + "\n".join(f"• {w}" for w in warnings[:10])
                     + (f"\n… and {len(warnings) - 10} more" if len(warnings) > 10 else ""))
    first, *rest = _chunks(lines)                # trust notes can be many: the rest follows instead of being cut
    await say(interaction, first[:1990], file=discord.File(io.BytesIO(body), filename=filename))
    for msg in rest:
        await interaction.followup.send(msg[:1990], ephemeral=True)


AMBIGUOUS = object()


def _day_of_draft(ctx, run, draft):
    """Which day a draft file belongs to, found by matching its fingerprint to the signups of each day that was
    exported (newest export first, then forced exports of open days, which are not marked exported but keep their
    role helpers; cancelled days last, so their import says so). Each try is a whole export, so days never exported
    are not tried. None match: the only exported day (its staleness is reported), AMBIGUOUS when several were,
    else None."""
    rows = [r for r in ctx.db.run_days(run["id"]) if r["exported_utc"] or r["export_role_helpers"] is not None]
    live = [r for r in rows if not r["cancelled_utc"]]
    exported = sorted((r for r in live if r["exported_utc"]), key=lambda r: r["exported_utc"], reverse=True)
    forced = [r for r in live if not r["exported_utc"]]
    for row in exported + forced + [r for r in rows if r["cancelled_utc"]]:
        data, _ = build_signups(ctx.db, run, ctx.cfg, row["day"], ctx.now(), export_role_helpers(ctx, run, row["day"]))
        if fingerprint(data) == draft.get("input_fingerprint"):
            return row["day"]
    if len(exported) > 1:
        return AMBIGUOUS
    return exported[0]["day"] if exported else None


async def draft_import(ctx, interaction, draft_file, name=None, day=None):
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    day_key = None
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_key = row["day"]
    _ensure_snapshots(ctx, run, day_key)
    if draft_file.size > MAX_DRAFT_BYTES:
        return await say(interaction, "That file is too large to be a draft.")
    await interaction.response.defer(ephemeral=True)
    try:
        draft = json.loads(await draft_file.read())
    except (ValueError, UnicodeDecodeError):
        return await say(interaction, "That file is not valid JSON.")
    if day_key is None and isinstance(draft, dict):
        day_key = _day_of_draft(ctx, run, draft)
        if day_key is AMBIGUOUS:
            return await say(interaction, "Draft refused: it doesn't match the current signups of any day. Import it "
                                          "again with day:<day> to see what changed for that day.")
    if _cancelled(ctx, run, day_key):
        return await say(interaction, _cancelled(ctx, run, day_key))
    try:
        s = import_draft(ctx.db, run, draft, ctx.cfg, day_key, ctx.now(), export_role_helpers(ctx, run, day_key))
    except DraftError as e:
        return await say(interaction, f"Draft refused: {e}")
    except DraftConflict:
        return await say(interaction, "That day already has confirmed parties, so a new draft cannot replace them.")
    if day_key:
        cf.after_import(ctx.db, run["id"], day_key)         # keep confirmations of people still in the same slot
    lines = [f"Draft stored for **{run['name']}**{', ' + day_label(day_key) if day_key else ''} "
             f"(status: draft, nothing is posted to players): "
             f"{s['parties']} parties in {s['slots']} slots, {s['seated']} players seated, "
             f"{s['no_party']} without a party, {s['placed_down']} placed below their prog."]
    if s["almost_full"]:
        lines.append(f"{s['almost_full']} almost full: add them with /draft view.")
    if day_key:
        lines += no_party.organizer_lines(ctx.db, run["id"], day_key)
    for _, slot, reason in s["slot_notes"][:5]:
        lines.append(f"• {slot}: {reason}")
    if len(s["slot_notes"]) > 5:
        lines.append(f"… and {len(s['slot_notes']) - 5} more unfilled slots.")
    prompted = [sl["id"] for sl in (ctx.db.slots_on(run["id"], day_key) if day_key else ctx.db.run_slots(run["id"]))
                if cf.prompt_rows(ctx.db, sl["id"]).get("draft")]
    if prompted:
        lines.append("The confirmation messages already posted now show the new parties.")
    await say(interaction, "\n".join(lines)[:1990])
    for sid in prompted:                                 # after the reply: Discord edits can take a moment
        try:
            await cf.refresh_prompts(ctx, sid)
        except Exception:
            logging.getLogger("raidbot").exception("refreshing the confirmation message of slot %s failed", sid)


async def draft_confirm(ctx, interaction, name=None, day=None):
    """Ask the members of a day's draft parties to confirm: one message per slot in the parties channel."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_key = row["day"]
    else:
        waiting = ctx.db.days_with_draft(run["id"])
        if not waiting:
            return await say(interaction, f"**{run['name']}** has no draft to confirm. Import one with /draft import.")
        day_key = waiting[0]
    if _cancelled(ctx, run, day_key):
        return await say(interaction, _cancelled(ctx, run, day_key))
    drafts, approved = ctx.db.day_party_counts(run["id"], day_key)
    if drafts == 0:
        return await say(interaction, f"{day_label(day_key)} has no draft parties" +
                         (" (it is already approved: players are asked in their party threads)." if approved else
                          ". Import one with /draft import."))
    channel_id = server_setting(ctx, interaction.guild_id, "parties_channel_id")
    channel = await find_channel(ctx, channel_id)
    if channel is None:
        return await say(interaction, "I need the parties channel to ask people, but it is not set or I cannot "
                                      "find it any more (deleted, or I lost access). Use /settings set parties_channel.")
    await interaction.response.defer(ephemeral=True)
    asked, pinged, errors = await cf.post_draft_prompts(ctx, run, day_key, channel)
    lines = [f"Asked for confirmation for **{run['name']}**, {day_label(day_key)}: {asked} slot(s), "
             f"{pinged} player(s) pinged. Follow it with /party dashboard."]
    if errors:
        lines.append("Some posts failed (run it again to retry):\n" + "\n".join(f"• {e}" for e in errors[:5]))
    await say(interaction, "\n".join(lines)[:1990])


async def party_dashboard(ctx, interaction, name=None, day=None):
    """Organizers: the status dashboard (parties and threads that need attention)."""
    from .dashboard import open_dashboard
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    day_key = None
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_key = row["day"]
    if not await open_dashboard(ctx, interaction, run, day_key):
        await say(interaction, f"**{run['name']}** has no parties yet. Import a draft with /draft import.")


async def refresh_card_safely(ctx, run):
    """Bring the event's announcement up to date; never in the way of the command that changed the event."""
    from . import announce_card
    if run is None:
        return
    try:
        await announce_card.refresh_card(ctx, ctx.db.run(run["id"]))
    except Exception:
        logging.getLogger("raidbot").exception("updating the announcement of run %s failed", run["id"])


async def draft_approve(ctx, interaction, name=None, day=None):
    """Confirm one day's draft parties and post them (one thread per party, holding its message)."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_key = row["day"]
    else:
        waiting = ctx.db.days_with_draft(run["id"])
        if not waiting:
            return await say(interaction, f"**{run['name']}** has no draft to approve. Import one with /draft import.")
        day_key = waiting[0]
    await approve_day(ctx, interaction, run, day_key)


async def draft_view(ctx, interaction, name=None, day=None):
    """Organizers: a day's draft on a private screen (parties, targets, prog, who has no party)."""
    from . import draft_view as dv
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None or not await roles_only(ctx, interaction, run):
        return
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_key = row["day"]
    else:
        waiting = ctx.db.days_with_draft(run["id"])
        if not waiting:
            return await say(interaction, f"**{run['name']}** has no draft waiting.")
        day_key = waiting[0]
    await dv.show(ctx, interaction, run, day_key)


async def approve_day(ctx, interaction, run, day_key):
    """Approve and post one day, once the caller checked who is asking. Also used from a DM (no server there)."""
    if _cancelled(ctx, run, day_key):
        return await say(interaction, _cancelled(ctx, run, day_key))
    drafts, approved = ctx.db.day_party_counts(run["id"], day_key)
    channel_id = server_setting(ctx, run["guild_id"], "parties_channel_id")
    missing = [s for s, ps in ctx.db.approved_slots(run["id"], day_key) if any(not p["message_id"] for p, _ in ps)]
    if drafts == 0 and approved == 0:
        return await say(interaction, f"{day_label(day_key)} has no draft to approve. Import one with /draft import.")
    if drafts == 0 and not (channel_id and missing):
        return await say(interaction, f"{day_label(day_key)} is already approved.")
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    n = ctx.db.confirm_day(run["id"], day_key) if drafts else 0
    head = (f"Approved {n} parties for **{run['name']}**, {day_label(day_key)}." if drafts
            else f"{day_label(day_key)} was already approved; posting the parties that are missing.")
    await refresh_card_safely(ctx, run)                      # the announcement now says "parties posted"
    if not channel_id:
        return await say(interaction, head + " No parties channel is set (use /settings set), so nothing was posted. "
                                              "Players see their party under /myschedule.")
    channel = await find_channel(ctx, channel_id)
    if channel is None:
        return await say(interaction, head + f" I could not find channel {channel_id} (deleted, or I lost access), so nothing was posted. "
                                              "Players see their party under /myschedule. Run /draft approve again "
                                              "after fixing the parties channel with /settings set to post them.")
    posted, errors = await post_day_parties(ctx, run, day_key, channel)
    lines = [f"{day_label(day_key)} is already approved, and its parties are posted."     # someone else was faster
             if not (drafts or posted or errors) else head + f" Posted {posted} parties."]
    problem = organizer_channel_problem(ctx, interaction)
    if problem:
        lines.append(problem)
    if errors:
        from .posting import day_retry_key
        waiting = ctx.db.retry("post_day", day_retry_key(run, day_key)) is not None
        lines.append(("Some posts failed because I'm missing a permission. I'll post them by myself once I have it "
                      f"(I retry every {ctx.cfg.get('retry_minutes', 10)} minutes; /settings retry tries now):\n"
                      if waiting else "Some posts failed (run /draft approve again to retry them):\n")
                     + "\n".join(f"• {e}" for e in errors[:5]))
    await say(interaction, "\n".join(lines)[:1990])


# ---------------------------------------------------------------- /rate and /votes

async def rate(ctx, interaction):
    """Fallback for a lost thread message: the parties this player can still rate."""
    parties = rateable_parties(ctx, interaction.user.id)
    if not parties:
        return await say(interaction, "You have no finished party to answer for right now. It opens when a slot ends "
                                      f"and closes {ctx.cfg['vote_window_hours']} hours later.")
    view = RateListView(ctx, parties)
    note = "\n(Showing the 20 most recent.)" if len(parties) > 20 else ""
    await interaction.response.send_message("Pick a party. Only you can see your answer." + note,
                                            view=view, ephemeral=True)


def _chunks(lines, limit=1900):
    out, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    return out + [cur] if cur else out


async def votes_summary(ctx, interaction):
    """Organizers: likes and dislikes received per player, no voter identities, small totals hidden."""
    if not await require_organizer(ctx, interaction):
        return
    counts = summary_counts(ctx.db, ctx.cfg, ctx.now())
    floor = ctx.cfg["vote_floor"]
    shown, hidden = [], 0
    for pid, (likes, dislikes) in counts.items():
        if likes + dislikes < floor:
            hidden += 1
            continue
        player = ctx.db.get_player(pid)
        shown.append((player["display_name"] if player else pid, likes, dislikes))
    shown.sort(key=lambda t: t[0].lower())
    days = ctx.cfg["vote_expiry_days"]
    head = (f"Votes received in the last {days} days (like / dislike). Players with fewer than {floor} votes are "
            "hidden. No voter names are stored in this view.")
    if not shown:
        return await say(interaction, head + "\nNobody has enough votes to show yet.")
    lines = [f"{name}: {likes} / {dislikes}" for name, likes, dislikes in shown]
    if hidden:
        lines.append(f"({hidden} more with fewer than {floor} votes not shown)")
    first, *rest = _chunks([head, *lines])
    await say(interaction, first)
    for msg in rest:
        await interaction.followup.send(msg, ephemeral=True)


# ---------------------------------------------------------------- /settings (per server)

SETTING_LABELS = {"organizer_role_id": "Organizer role", "reminder_channel_id": "Reminder channel",
                  "parties_channel_id": "Parties channel", "user_panel_channel_id": "User panel channel"}


def _setting_mention(key, value):
    return f"<@&{value}>" if key == "organizer_role_id" else f"<#{value}>"


def settings_lines(ctx, guild_id):
    lines = []
    for key, label in SETTING_LABELS.items():
        own, default = ctx.db.guild_setting(guild_id, key), server_setting(ctx, guild_id, key)
        if own:
            lines.append(f"**{label}:** {_setting_mention(key, own)}")
        elif default:
            lines.append(f"**{label}:** {_setting_mention(key, default)} (bot default)")
        else:
            lines.append(f"**{label}:** not set")
    lines.append(cleanup_line(ctx, guild_id))
    source = ctx.db.guild_lyrics(guild_id)
    lines.append(f"**Announcement lyrics:** {source}" if source else "**Announcement lyrics:** not set")
    tz = ctx.db.guild_setting(guild_id, "timezone")
    lines.append(f"**Timezone:** {tz} (for players who haven't set their own)" if tz
                 else f"**Timezone:** {ctx.cfg['timezone']} (bot default)")
    waiting = len(ctx.db.retries_of(guild_id))
    if waiting:
        lines.append(f"**Waiting on a permission:** {waiting} action{'s' if waiting != 1 else ''}; I retry every "
                     f"{ctx.cfg.get('retry_minutes', 10)} minutes, or use /settings retry once it's fixed.")
    return lines


def cleanup_line(ctx, guild_id):
    from .votes import cleanup_days
    own, days = ctx.db.guild_cleanup_days(guild_id), cleanup_days(ctx.db, ctx.cfg, guild_id)
    text = "never" if not days else f"{days} day{'s' if days != 1 else ''} after the party ends"
    return f"**Thread cleanup:** {text}" + (" (bot default)" if own is None else "")


def channel_permission_warnings(key, channel, me):
    """What the bot is missing in a channel it was given (/settings set and show). Cached data only, no API call."""
    if me is None or channel is None or not hasattr(channel, "permissions_for"):
        return []
    perms = channel.permissions_for(me)
    if not perms.view_channel or not perms.send_messages:
        return [f"⚠ I can't post in {channel.mention}: I need View Channel and Send Messages there."]
    if key == "parties_channel_id" and not (perms.create_public_threads and perms.send_messages_in_threads):
        return [f"⚠ I need Create Public Threads and Send Messages in Threads in {channel.mention}."]
    if key == "parties_channel_id" and not perms.manage_threads:
        return [f"⚠ I need Manage Threads in {channel.mention} to remove swapped-out players from a party thread "
                "and to delete old party threads."]
    return []


def organizer_channel_problem(ctx, interaction):
    """A line for organizer replies when my warnings (missing permissions, export reminders) cannot reach the
    organizers' channel. Cached data only, so it is safe inside the 3 second answer window. '' when all is well."""
    guild = getattr(interaction, "guild", None)
    if guild is None:
        return ""
    channel_id = server_setting(ctx, interaction.guild_id, "reminder_channel_id")
    if not channel_id:
        if ctx.db.retries_of(interaction.guild_id):
            return ("⚠ No organizers' channel is set, so my warnings (missing permissions, export reminders) have "
                    "nowhere to go. Set one with /settings set reminder_channel.")
        return ""
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return (f"⚠ I can't find the organizers' channel <#{channel_id}> (deleted, or I can't see it), so my warnings "
                "(missing permissions, export reminders) don't reach you. Fix it with /settings set reminder_channel.")
    me = getattr(guild, "me", None)
    if me is None:
        return ""
    perms = channel.permissions_for(me)
    if not (perms.view_channel and perms.send_messages):
        return (f"⚠ I can't post in {channel.mention}, the organizers' channel: I need View Channel and Send Messages "
                "there, or my warnings (missing permissions, export reminders) don't reach you.")
    return ""


async def settings_problems(ctx, interaction):
    """Warnings for settings that point at something that is gone (a deleted channel, a deleted role) or that I
    cannot use (missing permissions)."""
    out = []
    me = getattr(getattr(interaction, "guild", None), "me", None)
    for key, label in SETTING_LABELS.items():
        value = server_setting(ctx, interaction.guild_id, key)
        if not value:
            continue
        if key == "organizer_role_id":
            guild = getattr(interaction, "guild", None)
            if guild is not None and guild.get_role(int(value)) is None:
                out.append(f"⚠ **{label}** points at a role that no longer exists. Set it again with /settings set.")
        else:
            channel = await find_channel(ctx, value)
            if channel is None:
                out.append(f"⚠ **{label}** points at a channel that was deleted or that I cannot see. "
                           "Set it again with /settings set (or /settings clear).")
            else:
                out += channel_permission_warnings(key, channel, me)
    return out


async def require_manage_server(interaction):
    perms = interaction.user.guild_permissions
    if perms.manage_guild or perms.administrator:
        return True
    await say(interaction, "Only people with Manage Server can change these settings.")
    return False


async def settings_show(ctx, interaction):
    if not await require_organizer(ctx, interaction):
        return
    lines = ["**Server settings**", *settings_lines(ctx, interaction.guild_id)]
    lines += await settings_problems(ctx, interaction)
    await say(interaction, "\n".join(lines))


async def settings_retry(ctx, interaction):
    """Try now everything of this server that failed for a missing permission, and say what still fails."""
    from .retries import run_due
    if not await require_organizer(ctx, interaction):
        return
    if not ctx.db.retries_of(interaction.guild_id):
        return await say(interaction, "Nothing is waiting on a permission. 👍")
    await interaction.response.defer(ephemeral=True)
    done, failing = await run_due(ctx, interaction.guild_id, force=True)
    lines = []
    if done:
        lines.append("✅ Done now:\n" + "\n".join(f"• {w}" for w in done[:10]))
    if failing:
        lines.append("⚠ Still missing a permission for:\n" + "\n".join(f"• {w}" for w in failing[:10])
                     + f"\nI'll keep trying every {ctx.cfg.get('retry_minutes', 10)} minutes.")
    if not lines:
        lines.append("Nothing was left to do: what was waiting is gone (a deleted party or thread).")
    problem = organizer_channel_problem(ctx, interaction)
    if problem:
        lines.append(problem)
    await say(interaction, "\n".join(lines)[:1990])


async def settings_set(ctx, interaction, organizer_role=None, reminder_channel=None, parties_channel=None,
                       user_panel_channel=None, thread_cleanup_days=None, lyrics=None, timezone=None):
    if not await require_manage_server(interaction):
        return
    if timezone is not None:
        timezone = timezone.strip()
        if not valid_timezone(timezone):
            return await say(interaction, f"'{timezone}' is not a timezone name. Pick one from the list, like "
                                          "Europe/London. Nothing was saved.")
        ctx.db.set_guild_setting(interaction.guild_id, "timezone", timezone)
    given = {"organizer_role_id": organizer_role, "reminder_channel_id": reminder_channel,
             "parties_channel_id": parties_channel, "user_panel_channel_id": user_panel_channel}
    given = {k: v for k, v in given.items() if v is not None}
    if thread_cleanup_days is not None:
        ctx.db.set_guild_cleanup_days(interaction.guild_id, max(0, min(int(thread_cleanup_days), 60)))
    notes = []
    if lyrics is not None and lyrics.strip():
        notes += await _set_lyrics(ctx, interaction, lyrics.strip())
    if lyrics is not None and not lyrics.strip():
        notes.append("⚠ Announcement lyrics not saved: give a playlist URL (or use /settings clear to remove them).")
    if not given and (thread_cleanup_days is not None or lyrics is not None or timezone is not None):
        return await say(interaction, "\n".join(["Saved.", *settings_lines(ctx, interaction.guild_id), *notes])[:1990])
    if not given:
        return await say(interaction, "Pick at least one option to set.\n"
                         + "\n".join(settings_lines(ctx, interaction.guild_id)))
    from . import panel                                         # panel imports handlers
    warnings = notes
    me = interaction.guild.me
    for key, obj in given.items():
        if key == "user_panel_channel_id":
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)  # posting and pinning can take a moment
            warnings.extend(await panel.install_panel(ctx, interaction.guild_id, obj))
            continue
        ctx.db.set_guild_setting(interaction.guild_id, key, obj.id)
        if key == "reminder_channel_id":
            from .party_views import channel_is_public
            if channel_is_public(obj):
                warnings.append(f"⚠ Everyone can read {obj.mention}. Private help requests go to this channel, so "
                                "they will be refused until only organizers can see it.")
        if key != "organizer_role_id":
            warnings += channel_permission_warnings(key, obj, me)
    await say(interaction, "\n".join(["Saved.", *settings_lines(ctx, interaction.guild_id), *warnings])[:1990])


async def _set_lyrics(ctx, interaction, source):
    """Check the source with luneby (a lookup: defer first) and save it. Returns note lines for the reply."""
    from .lyrics import LyricsError, register
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    try:
        n = await register(ctx, interaction.guild_id, source)
    except LyricsError as e:
        return [f"⚠ Announcement lyrics not saved: {e}."]
    ctx.db.set_guild_lyrics(interaction.guild_id, source[:300])
    return [f"🎵 Announcement lyrics come from {source} ({n} songs)."]


async def settings_clear(ctx, interaction, setting):
    if not await require_manage_server(interaction):
        return
    if setting == "timezone":
        ctx.db.set_guild_setting(interaction.guild_id, "timezone", None)
        return await say(interaction, "\n".join(["Cleared **Timezone**.", *settings_lines(ctx, interaction.guild_id)]))
    if setting == "lyrics_source":
        ctx.db.set_guild_lyrics(interaction.guild_id, None)
        return await say(interaction, "\n".join(["Cleared **Announcement lyrics**.",
                                                 *settings_lines(ctx, interaction.guild_id)]))
    if setting == "thread_cleanup_days":
        ctx.db.set_guild_cleanup_days(interaction.guild_id, None)
        return await say(interaction, "\n".join(["Cleared **Thread cleanup**.", *settings_lines(ctx, interaction.guild_id)]))
    if setting not in SETTING_LABELS:
        return await say(interaction, "That is not a setting.")
    if setting == "user_panel_channel_id":
        from . import panel
        await panel.remove_panel(ctx, interaction.guild_id)
    ctx.db.set_guild_setting(interaction.guild_id, setting, None)
    await say(interaction, "\n".join([f"Cleared **{SETTING_LABELS[setting]}**.", *settings_lines(ctx, interaction.guild_id)]))


# ---------------------------------------------------------------- /feedback (organizers)

def _name(ctx, pid):
    player = ctx.db.get_player(pid)
    return player["display_name"] if player else str(pid)


async def feedback_summary(ctx, interaction):
    """Organizers: per player, how many different players said they fell short of the party's expectations, and why. Names no reporter."""
    if not await require_organizer(ctx, interaction):
        return
    from . import holdbacks
    lines = holdbacks.summary_lines(ctx)
    head = (f"Expectation reports from the last {ctx.cfg['vote_expiry_days']} days. ×N is the number of different players "
            "who named them; names of reporters are never shown. Use /feedback player to read the notes and dismiss "
            "a report that looks like misuse.")
    if not lines:
        return await say(interaction, head + "\nNothing to show yet.")
    first, *rest = _chunks([head, *lines])
    await say(interaction, first)
    for msg in rest:
        await interaction.followup.send(msg, ephemeral=True)


async def debug_apicost(ctx, interaction, name, world):
    """Organizers: what registering any FFLogs character (name + world) would cost in API points: the prog map scan
    over every fight with a prog point file, from scratch. It stores nothing."""
    if not await require_organizer(ctx, interaction):
        return
    if ctx.fflogs is None:
        return await say(interaction, "FFLogs is not configured (fflogs_client_id / fflogs_client_secret).")
    from . import apicost
    char = ctx.db.character_named(name.strip(), world.strip())
    char = ({k: char[k] for k in char.keys()} if char is not None       # any character FFLogs knows, registered or not
            else {"id": None, "name": name.strip(), "world": world.strip(), "fflogs_id": None})
    await interaction.response.defer(ephemeral=True)
    try:
        result = await apicost.measure_scan(ctx, char)
    except FFLogsError as e:
        return await say(interaction, f"FFLogs problem: {e}")
    await say(interaction, "\n".join(apicost.lines(result))[:1990])


async def debug_apilist(ctx, interaction, name, world, sizes="30,60,90"):
    """Organizers: what listing a character's newest reports WITH their pulls of each fight costs (stores nothing)."""
    if not await require_organizer(ctx, interaction):
        return
    if ctx.fflogs is None:
        return await say(interaction, "FFLogs is not configured (fflogs_client_id / fflogs_client_secret).")
    try:
        wanted = tuple(int(x) for x in sizes.replace(" ", "").split(",") if x)
    except ValueError:
        wanted = ()
    if not wanted or any(not 1 <= n <= 100 for n in wanted) or len(wanted) > 4:
        return await say(interaction, "Sizes: up to four numbers from 1 to 100, like 30,60,90.")
    from . import apicost
    from .prog_queue import scoreable_fights
    char = ctx.db.character_named(name.strip(), world.strip())
    if char is None:
        char = {"id": None, "name": name.strip(), "world": world.strip(), "fflogs_id": None}
    fights = scoreable_fights(ctx)
    if not fights:
        return await say(interaction, "No fight has a usable prog point file (see /debug sync_checkpoints).")
    await interaction.response.defer(ephemeral=True)
    try:
        result = await apicost.measure_list(ctx, char, fights, wanted)
    except FFLogsError as e:
        return await say(interaction, f"FFLogs problem: {e}")
    await say(interaction, "\n".join(apicost.list_lines(result))[:1990])


async def prog_check(ctx, interaction, member, content=None):
    """Organizers: selected, reached (FFLogs) and expected prog of one player."""
    if not await require_organizer(ctx, interaction):
        return
    fight = await _debug_fight(ctx, interaction, content)
    if fight is None:
        return
    from .prog_check import queue_rechecks, report_lines
    try:
        queue_rechecks(ctx, member.id, fight)                                # stale FFLogs data: look again (queued)
    except Exception:                                                        # never in the way of the report
        logging.getLogger("raidbot").exception("queueing an FFLogs recheck for /feedback prog failed")
    first, *rest = _chunks(report_lines(ctx, member.id, fight, interaction.guild_id))              # the FFLogs map can make it long
    await say(interaction, first)
    for msg in rest:
        await interaction.followup.send(msg, ephemeral=True)


async def feedback_player(ctx, interaction, player=None):
    """Organizers: the reports about one player (or the newest about everyone), with dismiss / restore. Anonymous."""
    if not await require_organizer(ctx, interaction):
        return
    from .holdbacks import ReviewView
    view = ReviewView(ctx, interaction.user.id, None if player is None else str(player.id))
    await interaction.response.send_message(view.text(), view=view, ephemeral=True)


# ---------------------------------------------------------------- /debug (testing only)

async def debug_complete(ctx, interaction, name=None, day=None):
    """Testing aid: make the approved slots of a run (or one day) count as just ended, so the
    "Rate your party" button is posted by the next minute-loop pass and voting can be tried.

    It moves each slot's start into the past, so the end (start + actual_minutes or minutes) is one
    minute ago. Slots that already ended are left alone."""
    if not await require_organizer(ctx, interaction):
        return
    run = await find_run(ctx, interaction, name)
    if run is None:
        return
    if day:
        row = await find_day(ctx, interaction, run, day)
        if row is None:
            return
        day_keys = [row["day"]]
    else:
        day_keys = [d["day"] for d in ctx.db.run_days(run["id"])]
    now = ctx.now()
    moved, already = [], 0
    for day_key in day_keys:
        for slot, _parties in ctx.db.approved_slots(run["id"], day_key):
            minutes = slot["actual_minutes"] or slot["minutes"]      # same rule as votes.slot_end
            if slot_end(slot) <= now:
                already += 1
                continue
            ctx.db.move_slot_start(slot["id"], now - timedelta(minutes=minutes + 1))
            moved.append(slot["slot_key"])
    if not moved and not already:
        return await say(interaction, "No approved parties to complete. Run /draft approve first.")
    lines = [f"Marked {len(moved)} slot(s) of **{run['name']}** as ended: {', '.join(moved) or 'none'}."]
    if already:
        lines.append(f"{already} slot(s) had already ended and were left alone.")
    lines.append("The rating button appears in each party's thread within a minute (or use /rate).")
    await say(interaction, "\n".join(lines)[:1990])


async def _debug_day(ctx, interaction, name, day):
    """(run, day key) for a /debug command, or (None, None) after telling the organizer what went wrong."""
    if not await require_organizer(ctx, interaction):
        return None, None
    run = await find_run(ctx, interaction, name)
    if run is None:
        return None, None
    if not day:
        return run, None
    row = await find_day(ctx, interaction, run, day)
    return (run, row["day"]) if row else (None, None)


async def debug_parties(ctx, interaction, member, day, count=1, role=None, time=None, name=None, target=0):
    """Testing aid: `count` approved parties on `day` with `member` in each (one per slot) and test players."""
    from . import debug_tools
    run, day_key = await _debug_day(ctx, interaction, name, day)
    if run is None:
        return
    await interaction.response.defer(ephemeral=True)              # creating threads takes a moment
    lines = await debug_tools.make_parties(ctx, run, day_key, member.id, member.display_name, count=count, role=role,
                                           time=time, target=target, actor_id=interaction.user.id)
    await say(interaction, "\n".join(lines)[:1990])


async def debug_clear_day(ctx, interaction, day, name=None):
    """Testing aid: delete every party of a day, with its threads and confirmations."""
    from . import debug_tools
    run, day_key = await _debug_day(ctx, interaction, name, day)
    if run is None:
        return
    await interaction.response.defer(ephemeral=True)
    await say(interaction, "\n".join(await debug_tools.clear_day(ctx, run, day_key))[:1990])


async def debug_cleanup(ctx, interaction, day=None, name=None):
    """Testing aid: delete the threads of ended parties now, without waiting thread_cleanup_days."""
    from . import debug_tools
    run, day_key = await _debug_day(ctx, interaction, name, day)
    if run is None:
        return
    await interaction.response.defer(ephemeral=True)
    await say(interaction, "\n".join(await debug_tools.cleanup_now(ctx, run, day_key))[:1990])


async def _debug_fight(ctx, interaction, content):
    fight = _fight_for(ctx, content)
    if fight is None:
        known = ", ".join(f["short_name"] or f["name"] for f in ctx.db.fights())
        await say(interaction, f"Say which fight (content). Known: {known}.")
    return fight


def _prog_text(cps, idx):
    from .services import checkpoint_label
    return f"**{checkpoint_label(cps, idx)}** (#{idx})"


async def debug_recheck(ctx, interaction, member=None, content=None):
    """Testing aid for the stale-prog rechecks. With a member: run the recheck /feedback prog and the signup do, and say
    for each of their characters whether a lookup was queued and why. Without: recheck everyone
    signed up to an open run now. The lookups themselves run through the normal queue (/feedback prog shows them)."""
    if not await require_organizer(ctx, interaction):
        return
    from . import prog_queue
    from .holdbacks import _name
    from .prog_check import REASON_WORDS, queue_rechecks, recheck_plan
    if not prog_queue.enabled(ctx):
        return await say(interaction, "FFLogs lookups are off (no FFLogs client, or prog_jobs_enabled is false).")
    if member is None:
        queued = prog_queue.queue_signup_rechecks(ctx, source="debug")
        lines = [f"Looked at {getattr(ctx, 'signup_recheck_players', 0)} signed-up player(s) in open runs: "
                 f"queued {len(queued)}."]
        lines += [f"• {_name(ctx, did)}: {name} ({REASON_WORDS[r]})" for did, name, r in queued]
        if not queued:
            lines.append("Nothing stale, or the lookups are already waiting. /debug recheck member says why per character.")
    else:
        fight = await _debug_fight(ctx, interaction, content)
        if fight is None:
            return
        plan = recheck_plan(ctx, member.id, fight)
        queued = queue_rechecks(ctx, member.id, fight, source="debug", plan=plan)
        lines = [f"Recheck for **{member.display_name}** · {fight['short_name'] or fight['name']}:"]
        if not plan:
            lines.append("No verified character, or the fight's prog point file is not usable.")
        for c, reason, why in plan:
            did = c["name"] in queued
            lines.append(f"• {c['name']} @ {c['world']}: " + (f"queued a {REASON_WORDS[reason]} ({why})" if did else
                         f"not queued ({why})" if not reason else f"not queued ({why}; an identical lookup is waiting)"))
        if queued:
            lines.append("The lookups run within a few minutes; /feedback prog shows where they are in the queue.")
    first, *rest = _chunks(lines)
    await say(interaction, first)
    for msg in rest:
        await interaction.followup.send(msg, ephemeral=True)


async def debug_setprog(ctx, interaction, member, checkpoint, content=None):
    """Testing aid: set a player's current prog point by checkpoint index."""
    if not await require_organizer(ctx, interaction):
        return
    fight = await _debug_fight(ctx, interaction, content)
    if fight is None:
        return
    cps = ctx.db.checkpoints(fight["id"])
    if checkpoint not in {c["idx"] for c in cps}:
        return await say(interaction, f"Checkpoint must be a number from 0 to {max(c['idx'] for c in cps)}.")
    ctx.db.upsert_player(member.id, member.display_name, prog_index=checkpoint, fight_id=fight["id"], now=ctx.now())
    await say(interaction, f"{member.display_name}'s prog is now {_prog_text(cps, checkpoint)}.")


async def debug_sync_checkpoints(ctx, interaction, content=None):
    """Testing aid: re-read the fight's prog point file now (the bot also does this on every start).

    Stored prog numbers are moved to the new numbering by phase and name, never cleared."""
    if not await require_organizer(ctx, interaction):
        return
    fight = await _debug_fight(ctx, interaction, content)
    if fight is None:
        return
    try:
        doc = progscore.load_doc(ctx.cfg, fight)
        rep = progscore.sync_fight(ctx.db, doc, fight["short_name"])
    except progscore.ProgPointError as e:
        return await say(interaction, str(e))
    if not rep["changed"]:
        return await say(interaction, "The checkpoints already match the prog point file.")
    await say(interaction, f"Checkpoints replaced with the {len(doc['points'])} points of the prog point file; "
                           f"{rep['remapped']} stored prog number(s) moved to the new numbering.")


def _score_summary(db, cfg, doc, state, name, char, fight_id):
    """The stored pulls, the highest point, and per cleanup point how often the character got past it."""
    from . import cleanup_passes

    def show(h):
        return f"{h['phase']} {h['name']} (#{h['idx']})" if h else "nothing reached"

    lines = [f"**{name}**: {len(state['pulls'])} pull(s) stored.", f"Highest: {show(state.get('highest'))}"]
    cleanups = [p for p in doc["points"] if cleanup_passes.TAG in (p.get("tags") or [])]
    if cleanups and char["lodestone_id"]:
        prog = db.progress_of(char["lodestone_id"]).get(fight_id)
        shown, kills = (prog["checkpoint_idx"], prog["kills"] or 0) if prog else (None, 0)
        counts = db.cleanup_passes([char["lodestone_id"]], fight_id, cleanup_passes.counted_with(doc)).get(
            char["lodestone_id"])
        need = cfg.get("cleanup_passes_needed", 3)
        lines.append("Cleanup points (FFLogs):")
        for p in cleanups:
            label = f"{p['phase']} {p['name']}"
            if cleanup_passes.proven(p["idx"], shown, kills, None, cfg):
                lines.append(f"{label}: proven (cleared, or the logs are well past it)")
            elif counts is None:
                lines.append(f"{label}: not counted yet")
            else:
                lines.append(f"{label}: passed {counts.get(p['idx'], 0)}/{need}")
    return "\n".join(lines)


def _day(iso_text):
    return iso_text[:16].replace("T", " ") + " UTC" if iso_text else "?"


async def debug_score(ctx, interaction, member, count=10, character=None, reset=False, content=None,
                      hours=None):
    """Testing aid: score a player's recent FFLogs reports and store the highest point they reached. The prog they
    selected when signing up is never changed.

    hours = how far back to read reports (default cfg prog_fetch_hours = 48;
    0 = no limit). The prog never goes down: the highest confirmed point is stored and only raised."""
    if not await require_organizer(ctx, interaction):
        return
    if ctx.fflogs is None:
        return await say(interaction, "FFLogs is not configured (fflogs_client_id / fflogs_client_secret).")
    hours = ctx.cfg["prog_fetch_hours"] if hours is None else hours
    if not 1 <= count <= 30 or not 0 <= hours <= 24 * 365:
        return await say(interaction, "Count is how many recent reports to read: 1 to 30. Hours is how far back, "
                                      "0 for no limit.")
    fight = await _debug_fight(ctx, interaction, content)
    if fight is None:
        return
    try:
        doc = progscore.load_doc(ctx.cfg, fight)
    except progscore.ProgPointError as e:
        return await say(interaction, str(e))
    if not progscore.checkpoints_match(ctx.db, fight["id"], doc):
        return await say(interaction, "This fight's checkpoints do not match its prog point file, so the scored "
                                      "numbers would point at the wrong checkpoints. Run /debug sync_checkpoints first (the bot also syncs on every start).")
    chars = ch.list_characters(ctx.db, member.id)
    if character:
        chars = [c for c in chars if character.lower() in (c["name"].lower(), ch.label(c).lower())]
    if not chars:
        return await say(interaction, f"{member.display_name} has no matching verified character (/character add).")
    if len(chars) > 1:
        return await say(interaction, "More than one character: pick one with `character` ("
                                      + ", ".join(c["name"] for c in chars) + ").")
    char = chars[0]
    await interaction.response.defer(ephemeral=True)          # reading logs can take a while
    try:
        state, restarted = await progscore.score_character(ctx, char, doc, count=count, hours=hours, reset=reset)
    except FFLogsError as e:
        return await say(interaction, f"FFLogs problem: {e} Progress so far is kept; run it again to continue.")
    except progscore.ProgPointError as e:
        return await say(interaction, f"The prog point file is not usable: {e}")
    text = _score_summary(ctx.db, ctx.cfg, doc, state, ch.label(char), char, fight["id"])
    text += f"\nRead reports from the last {hours} hour(s)." if hours else "\nRead reports with no time limit."
    if restarted:
        text = f"Started over: {restarted}\n" + text
    chosen = state.get("highest")
    row, raised = progscore.record_result(ctx.db, char["id"], doc["encounter_id"], chosen, "normal", state, ctx.now())
    cps = {c["idx"]: c for c in ctx.db.checkpoints(fight["id"])}

    def label(idx):
        return f"{cps[idx]['phase']} {cps[idx]['name']} (#{idx})"
    text += (f"\nLatest highest: {label(chosen['idx'])}" if chosen else "\nLatest highest: nothing in this window")
    if row["confirmed_idx"] is not None:
        text += f"\nHighest confirmed: {label(row['confirmed_idx'])}, {row['confirmed_mode']}, {_day(row['confirmed_utc'])}" \
                + (" (new)" if raised else "")
    chosen_prog = (ctx.db.get_player(member.id, fight["id"]) or {"prog_index": None})["prog_index"]
    text += (f"\nThe prog {member.display_name} selected is unchanged: "
             + (label(chosen_prog) if chosen_prog is not None else "unset") + " (/feedback prog compares the two).")
    await say(interaction, text[:1990])


# ---------------------------------------------------------------- /party import

async def party_import(ctx, interaction, party_file):
    """Organizers: apply an edited party JSON (from the "Export JSON" button) to an approved party."""
    if not await require_organizer(ctx, interaction):
        return
    if party_file.size > 200_000:
        return await say(interaction, "That file is too big to be a party export.")
    try:
        data = json.loads((await party_file.read()).decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return await say(interaction, "That is not valid JSON.")
    if not isinstance(data, dict):
        return await say(interaction, "That is not a party export.")
    party_id, ops, warnings, errors = plan_import(ctx, data, interaction.guild_id)
    if errors:
        return await say(interaction, "Import refused, nothing changed:\n" + "\n".join("• " + e for e in errors))
    if not ops:
        return await say(interaction, "Nothing differs from the current party.")
    if warnings and data.get("force") is not True:
        return await say(interaction, "Import refused, nothing changed. Warnings (set \"force\": true in the file to "
                         "accept them):\n" + "\n".join("• " + w for w in warnings))
    await interaction.response.defer(ephemeral=True)
    from . import party_edit
    party = ctx.db.party(party_id)
    edit = []
    for op in ops:
        if op["kind"] == "swap":
            edit.append({"op": "swap", "party": party_id, "out": op["out"], "in": op["in"], "role": op["role"],
                         "reason": {"code": op["code"], "text": op["text"]}, "source": "import"})
        else:
            edit.append({"op": "role", "party": party_id, "player": op["player"], "role": op["role"], "source": "import"})
    result, _, problems = await party_edit.apply(ctx, interaction.guild_id, party["slot_id"], edit, interaction.user.id,
                                                 warnings=warnings or None)
    if result.errors:
        return await say(interaction, "Import refused, nothing changed:\n" + "\n".join("• " + e for e in result.errors))
    await say(interaction, "\n".join(result.lines + ["⚠ " + p for p in problems])[:1990])


# ---------------------------------------------------------------- /helper

def _fight_for(ctx, content):
    if content:
        return ctx.db.find_fight(content)
    fights = ctx.db.fights()
    return fights[0] if len(fights) == 1 else None
