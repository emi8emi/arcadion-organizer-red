"""Shared pieces for command handlers and the signup views."""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import discord

from .config import role_label
from .db import DB, parse_iso, split_roles
from .grid import GridConfig
from .characters import characters_line

log = logging.getLogger("raidbot")

MAX_PER_DAY = 8
MAX_PER_RUN = 99


async def find_channel(ctx, channel_id, warn=True):
    """The channel or thread with this id, or None. None means: not set, deleted, or the bot cannot see it
    (Discord answers 'not found' or 'forbidden' for those, which `ctx.get_channel` raises). Never raises, so a
    deleted channel can never crash a command; callers decide what to tell the organizer."""
    if ctx.get_channel is None or not channel_id:
        return None
    try:
        return await ctx.get_channel(int(channel_id))
    except (discord.HTTPException, ValueError, TypeError):
        if warn:
            log.warning("channel %s no longer exists or is not visible to the bot", channel_id)
        return None


def server_setting(ctx, guild_id, key):
    """A server's own value (/settings), else the bot-wide default, but the default only for the home server
    (GUILD_ID): another server's channels and role must never receive this one's, or the reverse."""
    own = ctx.db.guild_setting(guild_id, key)
    if own:
        return own
    home = ctx.cfg.get("home_guild_id")
    if home is not None and guild_id is not None and str(home) == str(guild_id):
        return ctx.cfg.get(key)
    return None


@dataclass
class Ctx:
    db: DB
    cfg: dict
    grid: GridConfig
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    lodestone: object = None
    fflogs: object = None
    get_channel: Optional[Callable] = None        # async (channel_id) -> channel or thread; set by the bot
    send_dm: Optional[Callable] = None            # async (user_id, text, view=None): DM a user, raises when Discord refuses
    role_members: Optional[Callable] = None       # (guild_id, role_id) -> ids of the role's members, or None when unknown
    emojis: dict = field(default_factory=dict)    # the bot application's emojis by name (<:MT:id>), set by the bot
    lyrics: object = None                         # bot.lyrics.Lyrics (luneby) for announcement flavor, or None
    owner_id: Optional[int] = None                # the bot's owner on Discord, set at startup: decides when the solver runs
    solver_seen: Optional[datetime] = None        # when the solver loop last ran (see solver_run.run_due)
    in_guild: Optional[Callable] = None           # (guild_id) -> is the bot in that server; None: assume it is
    not_joined: set = field(default_factory=set)  # servers already logged as not joined


def joined(ctx, guild_id):
    """Is the bot in this server? False for events of a server it left (or one copied in with test data): their
    Discord work is skipped (nothing tried, nothing queued for retry), said once in the log. Without a server list
    (tests, the bot still starting) every server counts as joined."""
    if ctx.in_guild is None or guild_id is None or ctx.in_guild(str(guild_id)):
        return True
    if str(guild_id) not in ctx.not_joined:
        ctx.not_joined.add(str(guild_id))
        log.info("Not in server %s: skipping its Discord updates (its events stay in the database).", guild_id)
    return False


def day_label(day):
    """'2026-11-02' -> 'Mon 02 Nov'"""
    return date.fromisoformat(day).strftime("%a %d %b")


def cutoff_of(day_row):
    return parse_iso(day_row["cutoff_utc"])


def run_last_slot_end(ctx, run):
    """When the event's last slot ends (scheduled), or None for an event without slots."""
    return ctx.db.run_last_slot_end(run["id"])


def event_phase(ctx, run):
    """'draft', 'open', 'closed' (signups over, parties still to play), 'finished' (closed and its last slot has
    ended) or 'cancelled'. Worked out each time, so it can't drift from the slots and cutoffs."""
    if run["cancelled_utc"]:
        return "cancelled"
    if run["status"] in ("draft", "open"):
        return run["status"]
    end = run_last_slot_end(ctx, run)
    return "finished" if end is not None and ctx.now() >= end else "closed"


def cancel_undoable(ctx, run):
    """A cancelled event whose undo window is still running."""
    return bool(run["cancelled_utc"]) and ctx.now() < parse_iso(run["cancel_undo_until_utc"])


def organizer_runs(ctx, guild_id):
    """The events organizers still work on: drafts, open and closed ones, and cancelled ones while they can be
    undone. Finished and cancelled events are history (still reachable by name)."""
    return [r for r in ctx.db.guild_runs(guild_id)
            if event_phase(ctx, r) in ("draft", "open", "closed") or cancel_undoable(ctx, r)]


def schedule_runs(ctx, guild_id, uid=None):
    """The events /myschedule lists: open and closed ones (parties still to play), cancelled ones where `uid` still
    has a party to play (the cancel notice says they may), else the newest event."""
    def listed(r):
        phase = event_phase(ctx, r)
        return phase in ("open", "closed") or (phase == "cancelled" and uid is not None and any(
            p["status"] == "confirmed" for p in ctx.db.player_parties(r["id"], uid)))
    runs = [r for r in ctx.db.guild_runs(guild_id) if listed(r)]
    if runs:
        return runs
    newest = ctx.db.get_run(guild_id)
    return [newest] if newest else []


def day_state(ctx, run, day_row):
    """'draft' (run not opened), 'open', 'closed' (signups over, not exported) or 'exported'."""
    if day_row["exported_utc"]:
        return "exported"
    if run["status"] == "draft":
        return "draft"
    if run["status"] != "open" or ctx.now() >= cutoff_of(day_row):
        return "closed"
    return "open"


def day_accepts_signups(ctx, run, day_row):
    """Players may change this day's ticks: the run is open and the day's cutoff has not passed.

    Deliberately independent of the export mark, so a day exported early with force can still change
    until its cutoff (the draft then goes stale and import refuses it).
    """
    return run["status"] == "open" and ctx.now() < cutoff_of(day_row)


def open_days(ctx, run):
    return [d for d in ctx.db.run_days(run["id"]) if day_accepts_signups(ctx, run, d)]


def signup_open(ctx, run, day=None):
    """(True, '') when players may change their signup, else (False, reason).

    Without `day`: is any day of the run still taking signups (roles, prog and limits are per player,
    so they only need one open day). With `day`: is that specific day open.
    """
    if run["status"] != "open":
        return False, "Signups for this run are not open."
    if day is None:
        if open_days(ctx, run):
            return True, ""
        return False, "Signups are closed for every day of this run."
    row = ctx.db.run_day(run["id"], day)
    if row is None:
        return False, "That day is not part of this run."
    if not day_accepts_signups(ctx, run, row):
        return False, f"Signups for {day_label(day)} closed {et_msg(cutoff_of(row))}."
    return True, ""


def day_summary_lines(ctx, run, only_day=None):
    """One line per day: its state and closing time (ET, then each viewer's own time)."""
    lines = []
    for row in ctx.db.run_days(run["id"]):
        if only_day and row["day"] != only_day:
            continue
        state = day_state(ctx, run, row)
        cutoff = et_msg(cutoff_of(row))
        when = {"open": f"open, closes {cutoff}", "draft": f"not open yet, would close {cutoff}",
                "closed": f"closed {cutoff}, not exported yet", "exported": f"exported (closed {cutoff})"}[state]
        lines.append(f"{day_label(row['day'])}: {when}")
    return lines


def clip_message(text, limit=1990):
    """Cut a message to Discord's length limit at a line break, so a timestamp token is never split."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return cut[:cut.rfind("\n")] if "\n" in cut else cut


def notice_above(notice, body, limit=2000):
    """A notice over a message body (the signup menu text): the body is kept whole, the notice shortened to fit."""
    room = limit - len(body) - 2
    if room < 40:
        return clip_message(body, limit)
    if len(notice) > room:
        notice = notice[:room - 1].rstrip() + "…"
    return f"{notice}\n\n{body}"


def validate_limits(per_day, per_run, drop, n_checkpoints):
    """Error text for out-of-range limits, or None. None values are 'not changing' and pass."""
    if per_day is not None and not 1 <= per_day <= MAX_PER_DAY:
        return f"Max parties per day must be between 1 and {MAX_PER_DAY}."
    if per_run is not None and not 1 <= per_run <= MAX_PER_RUN:
        return f"Max parties per run must be between 1 and {MAX_PER_RUN}."
    if per_day is not None and per_run is not None and per_run < per_day:
        return "Max per run cannot be smaller than max per day."
    if drop is not None and not 0 <= drop < n_checkpoints:
        return f"Placing lower must be between 0 (not OK) and {n_checkpoints - 1} checkpoints."
    return None


def fflogs_mark(selected, state, queued):
    """The sign-up list's FFLogs note for one player. `state` is DB.fflogs_state_of_players' entry (None: no
    character linked)."""
    if queued:
        return " · ⏳ FFLogs check queued"
    if state is None:
        return " · no character"
    if state["idx"] is None:
        return " · FFLogs: no logs" if state["scanned"] else " · FFLogs: not checked"
    if selected is None:
        return ""
    return " · ✅ FFLogs" if state["idx"] >= selected else f" · ⚠ FFLogs {selected - state['idx']} below"


def split_for_embeds(text):
    """(content, [embed texts]): a text too long for one message keeps its first line as the message and the rest
    goes into embeds (up to 4096 characters each, 6000 in all), cut at line breaks."""
    if len(text) <= 1990:
        return text, []
    first, rest = text.split("\n", 1)
    chunks, cur = [], ""
    for line in rest.splitlines():
        if cur and len(cur) + len(line) + 1 > 4000:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    chunks.append(cur)
    out, total = [], 0
    for c in chunks:
        if total + len(c) > 5900:
            break
        out.append(c)
        total += len(c)
    return clip_message(first), out


def role_icons(ctx, roles):
    """The roles as the bot's emojis (config.ROLE_EMOJI); a role without one falls back to its short text."""
    from .config import ROLE_EMOJI, ROLE_SHORT
    icons = [ctx.emojis.get(ROLE_EMOJI.get(r, "")) for r in roles]
    if all(icons):
        return "".join(icons)
    return "/".join(i or ROLE_SHORT[r] for i, r in zip(icons, roles))


def checkpoint_name(checkpoints, idx):
    """'P3 Gaols': checkpoint_label without the number, for dropdowns and filters."""
    label = checkpoint_label(checkpoints, idx)
    return label.split(": ", 1)[1] if ": " in label else label


def checkpoint_label(checkpoints, idx):
    """'9: P3 Gaols': the checkpoint number, its phase as P1, P2, ... and the point's name. Phases are numbered in
    the order they first appear in the fight's checkpoint list, so the boss name is not shown."""
    phases = []
    for c in sorted(checkpoints, key=lambda c: c["idx"]):
        if c["phase"] not in phases:
            phases.append(c["phase"])
    for c in checkpoints:
        if c["idx"] == idx:
            return f"{idx}: P{phases.index(c['phase']) + 1} {c['name']}"
    return "not set"


def limits_text(lim):
    drop = (f"OK with being placed up to {lim['drop_checkpoints']} checkpoint(s) below your prog"
            if lim["drop_checkpoints"] else "not OK with being placed below your prog")
    return f"Limits: up to {lim['max_per_day']} per day, {lim['max_per_run']} per run; {drop}."


def profile_text(ctx, run, discord_id):
    """Roles, prog and limits for one player, as short lines."""
    player = ctx.db.get_player(discord_id, run["fight_id"])
    cps = ctx.db.checkpoints(run["fight_id"])
    roles = split_roles(player["roles"]) if player else []
    prog = player["prog_index"] if player else None
    lines = [f"Roles: {', '.join(role_label(r) for r in roles) if roles else 'not set'} · Prog: {checkpoint_label(cps, prog)}",
             limits_text(ctx.db.get_limits(run["id"], discord_id, ctx.cfg))]
    lines.append(characters_line(ctx.db, discord_id))
    if not roles or prog is None:
        lines.append("⚠ Set your roles and prog, or organizers cannot use your signup.")
    return "\n".join(lines)


def tick_lines(ctx, run, keys, limit=30):
    """Ticked slots, ET then each viewer's own time."""
    start = {s["slot_key"]: parse_iso(s["start_utc"]) for s in ctx.db.run_slots(run["id"])}
    lines = [f"• {et_msg(start[k])}" for k in keys if k in start]
    if len(lines) > limit:
        extra = len(lines) - limit
        lines = lines[:limit] + [f"… and {extra} more"]
    return lines


def valid_timezone(name):
    """A real IANA zone name like Europe/London (legacy aliases like EST are refused)."""
    from zoneinfo import available_timezones
    return bool(name) and (name == "UTC" or "/" in name) and name in available_timezones()


def user_tz(ctx, user_id, guild_id):
    """The timezone to show and read a person's times in: their own (/availability timezone:), else the server's
    (/settings set timezone), else New York. Every server falls back the same way (unlike channels)."""
    player = ctx.db.get_player(str(user_id)) if user_id is not None else None
    own = player["tz"] if player is not None and "tz" in player.keys() else None
    if own:
        return own
    server = ctx.db.guild_setting(guild_id, "timezone") if guild_id is not None else None
    return server or ctx.cfg["timezone"]


def slot_time_label(start, ny_day, tz_name):
    """A slot as a person reads it where Discord timestamps don't render (dropdowns, labels): '22:00 GMT', or
    'Tue 09:00 AEDT' when it falls on another calendar day than its New York day. New York times read 'ET'."""
    local = start.astimezone(ZoneInfo(tz_name))
    day = local.strftime("%a ") if local.date().isoformat() != ny_day else ""
    return f"{day}{local:%H:%M} {tz_label(tz_name, start)}"


def status_label(status):
    """An event's status as organizers read it: a draft event is 'not open yet' (the solver's /draft is another thing)."""
    return {"draft": "not open yet"}.get(status, status)


TZ_NAMES = {                                       # what people call the zones of the timezone picker
    "Pacific/Honolulu": "Hawaii (US)", "America/Anchorage": "Alaska (US)", "America/Los_Angeles": "Pacific (US)",
    "America/Denver": "Mountain (US)", "America/Chicago": "Central (US)", "America/New_York": "Eastern (US)",
    "America/Halifax": "Atlantic (Canada)", "America/Sao_Paulo": "Brazil (Brasília)",
    "Europe/London": "UK & Ireland", "Europe/Paris": "Central Europe", "Europe/Helsinki": "Eastern Europe",
    "Europe/Moscow": "Moscow", "Asia/Dubai": "Gulf (Dubai)", "Asia/Kolkata": "India",
    "Asia/Bangkok": "Indochina (Bangkok)", "Asia/Singapore": "Singapore, Malaysia, Philippines",
    "Asia/Tokyo": "Japan & Korea", "Australia/Perth": "Western Australia", "Australia/Brisbane": "Queensland",
    "Australia/Adelaide": "Central Australia (Adelaide)", "Australia/Sydney": "Eastern Australia (Sydney)",
    "Pacific/Auckland": "New Zealand",
}


def tz_display(tz_name):
    """A timezone as players say it ('Pacific (US)'); a zone the picker doesn't list stays as typed."""
    return TZ_NAMES.get(tz_name, tz_name)


def tz_named(tz_name):
    """For confirmations: the friendly name with the real one, 'UK & Ireland (Europe/London)'."""
    name = tz_display(tz_name)
    return name if name == tz_name else f"{name} ({tz_name})"


def clock12(when):
    """'8:00 PM', '12:30 AM'."""
    return when.strftime("%I:%M %p").lstrip("0")


def local_clock(when, tz_name, ny_day):
    """`when` on the clock of `tz_name`, 12-hour, with the weekday when that's another day than the New York day."""
    local = when.astimezone(ZoneInfo(tz_name))
    day = local.strftime("%a ") if local.date().isoformat() != ny_day else ""
    return f"{day}{clock12(local)}"


SHARED_TZ = "America/New_York"


def slot_option(start, ny_day, tz_name):
    """A slot in the signup dropdown: (label, second line). Everyone reads the same New York time, 'ET', so players
    can name a slot to each other; the grey line under it is the player's own time ('your time: Tue 1:00 AM'), left
    out for players on New York time."""
    label = f"{local_clock(start, SHARED_TZ, ny_day)} ET"
    if tz_name == SHARED_TZ:
        return label, None
    return label, f"your time: {local_clock(start, tz_name, ny_day)}"


# Times people coordinate on read ET first ('8:00 PM ET'), then the reader's own time.

def et_clock(when):
    """'8:00 PM ET'."""
    return f"{clock12(when.astimezone(ZoneInfo(SHARED_TZ)))} ET"


def et_dated(when):
    """'Mon 28 Dec, 8:00 PM ET'."""
    return f"{when.astimezone(ZoneInfo(SHARED_TZ)):%a %d %b}, {et_clock(when)}"


def et_msg(when, dated=True):
    """For message text: ET, then a Discord tag that shows each reader their own clock (works in shared posts)."""
    return (f"{et_dated(when) if dated else et_clock(when)} "
            f"(your time: <t:{int(when.timestamp())}:{'f' if dated else 't'}>)")


def et_plain(when, tz_name, dated=False):
    """For dropdowns and labels, where Discord tags don't render: 'ET · yours <own clock>', the weekday added when the
    reader's day is another one; ET alone for a reader on New York time."""
    ny_day = when.astimezone(ZoneInfo(SHARED_TZ)).date().isoformat()
    text = et_dated(when) if dated else et_clock(when)
    return text if same_as_et(when, tz_name) else f"{text} · yours {local_clock(when, tz_name, ny_day)}"


def same_as_et(when, tz_name):
    """Whether `tz_name`'s clock reads like New York's at `when` (America/Toronto, US/Eastern, ...)."""
    return tz_name == SHARED_TZ or (when.astimezone(ZoneInfo(tz_name)).utcoffset()
                                    == when.astimezone(ZoneInfo(SHARED_TZ)).utcoffset())


def key_clock(slot_key):
    """A slot key's New York time as '8:00 PM ET' (shared labels: thread names, log lines)."""
    return f"{clock12(datetime.strptime(slot_key[11:16], '%H:%M'))} ET"


def et_offset(when, tz_name):
    """'your time is ET +5h' (or −3h, +10h30) at `when`, for tables of ET times; None for a clock that reads like ET."""
    if same_as_et(when, tz_name):
        return None
    diff = when.astimezone(ZoneInfo(tz_name)).utcoffset() - when.astimezone(ZoneInfo(SHARED_TZ)).utcoffset()
    minutes = int(diff.total_seconds() // 60)
    h, m = divmod(abs(minutes), 60)
    return f"your time is ET {'+' if minutes > 0 else '−'}{h}h{f'{m:02d}' if m else ''}"


def offset_summary(points, tz_name):
    """How the reader's clock differs from ET over an event, from [(day label, a time that day)] in order: 'your time is
    ET +5h', or 'your time is ET +4h, and ET +5h from Mon 02 Nov' when a daylight saving change moves it. None when
    it reads like ET throughout."""
    segments = []
    for label, when in points:
        text = et_offset(when, tz_name) or "your time is ET"
        if not segments or segments[-1][1] != text:
            segments.append((label, text))
    if not segments or segments == [(segments[0][0], "your time is ET")]:
        return None
    first, *rest = segments
    return first[1] + "".join(f", and {text[len('your time is '):]} from {label}" for label, text in rest)


def offset_line(rows, tz):
    """'Times below are ET; your time is ET +5h.' for a reader off New York time, else nothing."""
    first = next((r["slot"] for r in rows), None)
    text = et_offset(parse_iso(first["start_utc"]), tz) if first and tz else None
    return [f"Times below are ET; {text}."] if text else []


def slot_ts(start_utc, style="t"):
    """A slot's start as a Discord timestamp: each viewer sees it in their own timezone (message text only)."""
    start = parse_iso(start_utc) if isinstance(start_utc, str) else start_utc
    return f"<t:{int(start.timestamp())}:{style}>"


def shared_tz(ctx):
    """The timezone of labels everyone sees (thread names, public buttons): the grid's, shown as "ET"."""
    return ctx.grid.tz


def tz_label(tz_name, when):
    """'ET' for the shared New York labels, else the zone's abbreviation at that moment (BST, AEDT, +03)."""
    return "ET" if tz_name == "America/New_York" else when.astimezone(ZoneInfo(tz_name)).strftime("%Z")


def snapshotted_days_of(ctx, run, discord_id):
    """Days this player signed up for whose signups were already frozen at the cutoff, in order."""
    mine = {k[:10] for k in ctx.db.ticked_keys(run["id"], discord_id)}
    return [d["day"] for d in ctx.db.run_days(run["id"]) if d["snapshot_utc"] and d["day"] in mine]


def snapshot_note(ctx, run, discord_id):
    """Shown after a player edits roles, prog or limits, when some of their days are already frozen.

    Empty string when it does not apply.
    """
    days = snapshotted_days_of(ctx, run, discord_id)
    if not days:
        return ""
    names = ", ".join(day_label(d) for d in days[:3]) + (f" and {len(days) - 3} more" if len(days) > 3 else "")
    first_open = next(iter(open_days(ctx, run)), None)
    applies = f" This change applies from {day_label(first_open['day'])}." if first_open else ""
    return f"Your roles, prog and limits for {names} were saved at their cutoffs.{applies}"


def locked_prog_lines(ctx, run, discord_id, limit=10):
    """For /myschedule: the prog checkpoint locked in for each closed day the player signed up for."""
    cps = ctx.db.checkpoints(run["fight_id"])
    lines = []
    for d in snapshotted_days_of(ctx, run, discord_id):
        snap = ctx.db.snapshot_rows(run["id"], d).get(str(discord_id))
        if snap:
            lines.append(f"• {day_label(d)}: {checkpoint_label(cps, snap['prog_index'])}")
    if len(lines) > limit:
        lines = lines[:limit] + [f"… and {len(lines) - limit} more"]
    return ["Prog locked in at each closed day's cutoff:"] + lines if lines else []
