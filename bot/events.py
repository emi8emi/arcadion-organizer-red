"""The event spec: one JSON description of an event (a run), and the code that checks it and turns it into days.

Everything that creates an event goes through here: the guided form in Discord builds a spec, `/run create` with
an attached file reads one, and the dashboard can write the same JSON. `resolve` is pure (no Discord, it only
reads fights from the database) and reports every problem at once, so a form can show them live and a
dashboard can show them next to the fields. The spec is stored on the run (`runs.spec`), so an event can be
shown, exported and copied later exactly as it was made.

Spec (version 1), all times are wall-clock in the bot's grid timezone unless `cutoff_timezone` says otherwise:

    {
      "version": 1,
      "name": "UWU week 1",                       # 1-60 characters, unique per server (case-insensitive)
      "content": "Ultima Weapon (Ultimate)",       # a fight the bot knows (optional when mode is "availability")
      "mode": "roles",                             # "roles" (default): seven-role parties; "availability": only
      "party_size": 8,                             #   collect who can make which slot (like when2meet), looking for
                                                   #   groups of party_size (1-100, availability only)
      "first_start": "17:00",                      # defaults for every day: first and last slot start, slot length
      "last_start": "20:00",
      "slot_minutes": 90,
      "cutoff": {"time": "23:59", "days_before": 1},      # default signup cutoff for every day
      "cutoff_timezone": "America/Sao_Paulo",     # timezone the cutoff times and open_at are written in
      "days": [                                    # "2026-11-02" alone is shorthand for {"date": "2026-11-02"}
        "2026-11-02",
        {"date": "2026-11-04", "first_start": "19:00", "last_start": "21:00", "slot_minutes": 120,
         "cutoff_at": "2026-11-03 18:00"}          # a day can override the window, the slot length and its cutoff
      ],                                           # or {"from": "2026-11-02", "to": "2026-11-08"} for a whole range
      "announce": {"channel_id": "123", "ping_role_id": "456", "message": "Signups are open!",
                   "open_at": "2026-11-01 12:00"}   # every part optional; open_at opens the event by itself
    }

In "availability" mode players only tick slots: no roles, prog or limits, no cutoffs (each slot stays open until
it starts), no snapshots, no solver, no parties. `/run status` shows the grid card (bot/grid_card.py). Custom role
lists are not supported yet.

Slot starts of a day are first_start, first_start + slot_minutes, ... up to and including last_start. Every
field except name, content and days is optional (defaults come from config.json).
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones

from .grid import GridConfig, day_cutoff, day_slots, local_to_utc, parse_hm

SPEC_VERSION = 1
MODES = ("roles", "availability")
MAX_PARTY_SIZE = 100
NO_CUTOFF = "Availability events have no closing time: each slot stays open until it starts."
MAX_SLOTS_PER_DAY = 25                 # a player's slot menu holds 25
TOP_KEYS = {"version", "name", "content", "mode", "party_size", "first_start", "last_start", "slot_minutes", "cutoff", "cutoff_timezone",
            "days", "announce"}
DAY_KEYS = {"date", "first_start", "last_start", "slot_minutes", "cutoff_at"}
CUTOFF_KEYS = {"time", "days_before"}
ANNOUNCE_KEYS = {"channel_id", "ping_role_id", "message", "open_at"}
MIN_SLOT_MINUTES, MAX_SLOT_MINUTES = 15, 480
MAX_MESSAGE = 500
FIELD_NAMES = {                        # spec key -> the /run create field an organizer fills in
    "first_start": "First party starts at", "last_start": "Last party starts at",
    "slot_minutes": "Party length in minutes", "cutoff_at": "Signups close at", "cutoff.time": "Closing time",
    "cutoff.days_before": "How many days before", "cutoff_timezone": "Timezone", "announce.open_at": "Open signups at",
    "announce.message": "Message on the post", "party_size": "Group size",
}


def field_name(key):
    """An error's name for a spec key: the form field first, the key after, so the form and JSON specs both read it:
    'First party starts at (first_start)'."""
    return f"{FIELD_NAMES[key]} ({key})" if key in FIELD_NAMES else key


def _day(day):
    return day.strftime("%a %d %b")


@dataclass
class PlanDay:
    day: date
    slots: list
    cutoff_utc: datetime
    first_start: str
    last_start: str
    slot_minutes: int


@dataclass
class Plan:
    spec: dict                      # canonical: version set, days expanded, fight name as stored
    name: str
    fight: object
    cutoff_tz: str
    mode: str = "roles"
    party_size: int = None
    days: list = field(default_factory=list)
    open_at_utc: datetime = None
    announce: dict = field(default_factory=dict)

    @property
    def slots(self):
        return [s for d in self.days for s in d.slots]

    @property
    def cutoffs(self):
        return {d.day.isoformat(): d.cutoff_utc for d in self.days}


def parse_local(text, tz_name):
    """'2026-11-03 18:00' (or with a T) in `tz_name` -> aware UTC datetime. Raises ValueError."""
    if not isinstance(text, str):
        raise ValueError("not a text")
    naive = datetime.strptime(text.strip().replace("T", " "), "%Y-%m-%d %H:%M")
    return local_to_utc(naive, tz_name)            # a skipped hour raises with its own message


def _hm(value, what, err):
    try:
        if not isinstance(value, str):
            raise ValueError
        return parse_hm(value)
    except ValueError:
        err(f"{what} must look like 17:00.")
        return None


def _minutes(value, what, err):
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_SLOT_MINUTES <= value <= MAX_SLOT_MINUTES:
        err(f"{what} must be a whole number of minutes between {MIN_SLOT_MINUTES} and {MAX_SLOT_MINUTES}.")
        return None
    return value


def _date(value, what, err):
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value.strip())
    except ValueError:
        err(f"{what} must be a date as YYYY-MM-DD, like 2026-12-31.")
        return None


def _unknown(obj, allowed, where, err):
    extra = sorted(str(k) for k in set(obj) - allowed)
    if extra:
        err(f"Unknown field(s) in {where}: {', '.join(extra)}.")


def expand_days(raw, max_days, err):
    """The `days` field as a list of day dicts, sorted by date. Accepts dates, day dicts or {"from", "to"}."""
    if isinstance(raw, dict):
        _unknown(raw, {"from", "to"}, "days", err)
        start, end = _date(raw.get("from"), "days.from", err), _date(raw.get("to"), "days.to", err)
        if start is None or end is None:
            return []
        if end < start:
            err("days.to is before days.from.")
            return []
        if (end - start).days + 1 > max_days:
            err(f"An event can be at most {max_days} days long.")
            return []
        return [{"date": (start + timedelta(days=n)).isoformat()} for n in range((end - start).days + 1)]
    if not isinstance(raw, list) or not raw:
        err("days must list at least one day.")
        return []
    out = []
    for n, item in enumerate(raw, 1):
        if isinstance(item, str):
            item = {"date": item}
        if not isinstance(item, dict):
            err(f"Day {n} must be a date or an object with a date.")
            continue
        _unknown(item, DAY_KEYS, f"day {n}", err)
        out.append(dict(item))
    if len(out) > max_days:
        err(f"An event can be at most {max_days} days long.")
    return out


def resolve(spec, cfg, grid, db, now, stored=False):
    """Check a spec. Returns (Plan, []) when it is fine, else (None, [every problem found])."""
    errors = []
    err = errors.append
    if not isinstance(spec, dict):
        return None, ["The event must be a JSON object."]
    _unknown(spec, TOP_KEYS, "the event", err)
    if spec.get("version", SPEC_VERSION) != SPEC_VERSION:
        err(f"This bot reads event spec version {SPEC_VERSION}.")

    name = spec.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 60:
        err("Give the event a name of 1 to 60 characters.")

    mode = spec.get("mode", "roles")
    if mode not in MODES:
        err(f"mode must be one of: {', '.join(MODES)}.")
        mode = "roles"
    party_size = spec.get("party_size")
    if mode == "roles":
        if party_size is not None:
            err("party_size only applies to availability events; a role party's size comes from the party "
                "composition in config.json.")
    elif party_size is None:
        party_size = 8
    if party_size is not None and mode == "availability" and (
            isinstance(party_size, bool) or not isinstance(party_size, int) or not 1 <= party_size <= MAX_PARTY_SIZE):
        err(f"party_size must be a whole number from 1 to {MAX_PARTY_SIZE}.")
        party_size = None

    content = spec.get("content")
    fight = db.find_fight(content) if isinstance(content, str) and content.strip() else None
    if fight is None and mode == "availability" and not content:
        fights = db.fights()                       # no fight is needed; runs keep a placeholder so old code works
        fight = fights[0] if fights else None
        if fight is None:
            err("No fights are known to the bot yet.")
    elif fight is None:
        known = ", ".join(f["name"] for f in db.fights())
        err(f"I don't know the content '{content}'. Known: {known}." if content else "Pick the fight (content).")

    cutoff_tz = spec.get("cutoff_timezone") or cfg["timezone"]
    if (not isinstance(cutoff_tz, str) or cutoff_tz.strip() not in available_timezones()
            or not (stored or cutoff_tz.strip() == "UTC" or "/" in cutoff_tz)):
        # new specs: legacy names like EST are refused; `stored`: an event saved before that keeps its name
        err(f"{field_name('cutoff_timezone')}: '{cutoff_tz}' is not a timezone name like America/Sao_Paulo.")
        cutoff_tz = cfg["timezone"]
    cutoff_tz = cutoff_tz.strip()

    first_default = spec.get("first_start", grid.day_start)
    last_default = spec.get("last_start", grid.last_start)
    minutes_default = spec.get("slot_minutes", grid.slot_minutes)
    for value, what in ((first_default, "first_start"), (last_default, "last_start")):
        _hm(value, field_name(what), err)
    _minutes(minutes_default, field_name("slot_minutes"), err)

    no_cutoff = mode == "availability"           # each slot stays open until it starts
    if no_cutoff and not stored and spec.get("cutoff") is not None:
        err(NO_CUTOFF)
    cutoff = {} if no_cutoff else (spec.get("cutoff") or {})
    if not isinstance(cutoff, dict):
        err("The closing time (cutoff) must be an object like {\"time\": \"23:59\", \"days_before\": 1}.")
        cutoff = {}
    _unknown(cutoff, CUTOFF_KEYS, "cutoff", err)
    cutoff_hm = _hm(cutoff.get("time", cfg["cutoff_time"]), field_name("cutoff.time"), err)
    days_before = cutoff.get("days_before", cfg["cutoff_days_before"])
    if isinstance(days_before, bool) or not isinstance(days_before, int) or not 0 <= days_before <= 7:
        err(f"{field_name('cutoff.days_before')} must be a whole number from 0 (the day itself) to 7.")
        days_before = None

    days, canonical_days, seen = [], [], set()
    for item in expand_days(spec.get("days"), cfg["max_run_days"], err):
        day = _date(item.get("date"), "A day's date", err)
        if day is None:
            continue
        label = _day(day)
        if day in seen:
            err(f"{label} is listed twice.")
            continue
        seen.add(day)
        first = item.get("first_start", first_default)
        last = item.get("last_start", last_default)
        minutes = item.get("slot_minutes", minutes_default)
        first_t = _hm(first, f"{label}: {field_name('first_start')}", err)
        last_t = _hm(last, f"{label}: {field_name('last_start')}", err)
        minutes = _minutes(minutes, f"{label}: {field_name('slot_minutes')}", err)
        if None in (first_t, last_t, minutes):
            continue
        if last_t < first_t:
            err(f"{label}: the last party starts before the first one (last_start is before first_start).")
            continue
        slots = day_slots(day, GridConfig(grid.tz, minutes, first, last))
        if not slots:
            err(f"{label} has no party times.")
            continue
        if len(slots) > MAX_SLOTS_PER_DAY and not stored:       # an older event keeps its layout
            err(f"{label} has {len(slots)} party times, but a day can have at most {MAX_SLOTS_PER_DAY} (Discord's "
                "menu limit). Use longer parties or a shorter window.")
            continue
        if no_cutoff:
            if "cutoff_at" in item and not stored:
                err(NO_CUTOFF)
                continue
            item = {k: v for k, v in item.items() if k != "cutoff_at"}
            days.append(PlanDay(day, slots, slots[-1].start_utc, first, last, minutes))
            canonical_days.append(dict(item, date=day.isoformat()))
            continue
        if "cutoff_at" in item:
            try:
                closes = parse_local(item["cutoff_at"], cutoff_tz)
            except ValueError as e:
                err(f"{label}: {field_name('cutoff_at')} {e}." if "doesn't exist" in str(e) else
                    f"{label}: {field_name('cutoff_at')} must look like 2026-12-31 23:59 (YYYY-MM-DD HH:MM).")
                continue
        elif cutoff_hm is not None and days_before is not None:
            try:
                closes = day_cutoff(day, cutoff_hm, days_before, cutoff_tz)
            except ValueError as e:
                err(f"{label}: the closing time {e}; pick another time.")
                continue
        else:
            continue
        if closes >= slots[0].start_utc:
            err(f"The closing time for {label} must be before its first party ({first}). "
                "Use an earlier closing time, or more days before.")
            continue
        days.append(PlanDay(day, slots, closes, first, last, minutes))
        canonical_days.append(dict(item, date=day.isoformat()))

    announce = spec.get("announce") or {}
    open_at = None
    if not isinstance(announce, dict):
        err("announce must be an object.")
        announce = {}
    _unknown(announce, ANNOUNCE_KEYS, "announce", err)
    for key in ("channel_id", "ping_role_id"):
        v = announce.get(key)
        if v is not None and not (isinstance(v, (str, int)) and str(v).isdigit()):
            err(f"announce.{key} must be a Discord id (pick it from the menu).")
    message = announce.get("message")
    if message is not None and (not isinstance(message, str) or len(message) > MAX_MESSAGE):
        err(f"{field_name('announce.message')} must be text of at most {MAX_MESSAGE} characters.")
    if announce.get("open_at") is not None:
        try:
            open_at = parse_local(announce["open_at"], cutoff_tz)
        except ValueError as e:
            err(f"{field_name('announce.open_at')} {e}." if "doesn't exist" in str(e) else
                f"{field_name('announce.open_at')} must look like 2026-12-31 20:00 (YYYY-MM-DD HH:MM).")
        else:
            if open_at <= now:
                err(f"{field_name('announce.open_at')} is already in the past; leave it empty to open the event yourself.")
            elif days and open_at >= min(d.cutoff_utc for d in days):
                err(f"{field_name('announce.open_at')} must be before the first day's signups close.")
    if announce.get("open_at") is not None and not announce.get("channel_id"):
        pass                                           # opening by itself without a channel is allowed (no post)

    if errors:
        return None, errors
    days.sort(key=lambda d: d.day)
    canonical = dict(spec, version=SPEC_VERSION, name=name, mode=mode,
                     days=sorted(canonical_days, key=lambda d: d["date"]))
    if no_cutoff:
        canonical.pop("cutoff", None)
    if mode == "roles" or content:
        canonical["content"] = fight["name"]
    else:
        canonical.pop("content", None)
    if mode == "availability":
        canonical["party_size"] = party_size
    for key in ("cutoff_timezone",):
        if key in canonical:
            canonical[key] = cutoff_tz
    return Plan(canonical, name, fight, cutoff_tz, mode, party_size, days, open_at,
                {k: v for k, v in announce.items() if v}), []


def _range(slots, tz_name, ny_day):
    """'8:00 AM–11:00 PM ET · yours 5:00 AM–8:00 PM' (ET only for a New York reader)."""
    from .services import SHARED_TZ, clock12, local_clock, same_as_et
    first, last = slots[0].start_utc, slots[-1].start_utc
    ny = ZoneInfo(SHARED_TZ)
    if first == last:
        text = f"{clock12(first.astimezone(ny))} ET"
        return text if same_as_et(first, tz_name) else f"{text} · yours {local_clock(first, tz_name, ny_day)}"
    text = f"{clock12(first.astimezone(ny))}–{clock12(last.astimezone(ny))} ET"
    if not (same_as_et(first, tz_name) and same_as_et(last, tz_name)):
        text += f" · yours {local_clock(first, tz_name, ny_day)}–{local_clock(last, tz_name, ny_day)}"
    return text


def day_lines(plan, tz_name="America/New_York", yours=True):
    """One plain line per day, ET first and then `tz_name`'s clock: 'Mon 02 Nov: 4 party times, 5:00 PM–8:00 PM ET ·
    yours 2:00 PM–5:00 PM, 90 min each · signups close Sun 01 Nov, 11:59 PM ET · yours 8:59 PM' (availability
    events have no closing time). `yours=False` leaves the reader's clock out (a long event that wouldn't fit)."""
    from .services import SHARED_TZ, et_plain
    if not yours:
        tz_name = SHARED_TZ
    lines = []
    for d in plan.days:
        n = len(d.slots)
        line = (f"{_day(d.day)}: {n} party time{'' if n == 1 else 's'}, {_range(d.slots, tz_name, d.day.isoformat())}, "
                f"{d.slot_minutes} min each")
        if plan.mode != "availability":
            line += f" · signups close {et_plain(d.cutoff_utc, tz_name, dated=True)}"
        lines.append(line)
    return lines


def fitted_day_lines(plan, tz_name, budget):
    """`day_lines` with the reader's clock on each line, or, when that would pass `budget` characters, ET-only lines
    and one line saying how the reader's clock differs."""
    from .services import offset_summary
    full = day_lines(plan, tz_name)
    if len("\n".join(full)) <= budget:
        return full
    offset = offset_summary([(_day(d.day), d.slots[0].start_utc) for d in plan.days], tz_name)
    return day_lines(plan, yours=False) + ([f"({offset[0].upper()}{offset[1:]}.)"] if offset else [])


def describe(plan, tz_name="America/New_York", budget=1990):
    """Plain-text summary of a plan, for a preview or a confirmation; times in ET, then `tz_name`'s clock (one line
    for it instead when the day lines would make it longer than `budget`)."""
    from .services import et_plain
    kind = (f"availability only, groups of {plan.party_size}" if plan.mode == "availability"
            else plan.fight["name"])
    lines = [f"**{plan.name}** · {kind} · {len(plan.days)} days, {len(plan.slots)} party times"]
    tail = 400                                                     # the lines after the days, at most
    lines += [line if line.startswith("(") else f"• {line}" for line in fitted_day_lines(plan, tz_name, budget - len(lines[0]) - tail - 2 * len(plan.days))]
    a = plan.announce
    if a.get("channel_id"):
        extra = f", pinging <@&{a['ping_role_id']}>" if a.get("ping_role_id") else ""
        lines.append(f"Posted in <#{a['channel_id']}>{extra} when it opens.")
    if plan.open_at_utc:
        lines.append(f"Opens by itself {et_plain(plan.open_at_utc, tz_name, dated=True)}.")
    else:
        lines.append("Stays hidden from players until an organizer opens it with /run edit.")
    return "\n".join(lines)


def spec_from_run(db, run, cfg, grid):
    """The spec of a run: the stored one, or one rebuilt from its days and slots for runs made before specs."""
    if run["spec"]:
        return run["spec"] if isinstance(run["spec"], dict) else __import__("json").loads(run["spec"])
    from .db import parse_iso
    tz = ZoneInfo(grid.tz)
    by_day = {}
    for s in db.run_slots(run["id"]):
        by_day.setdefault(s["slot_key"][:10], []).append(s)
    days = []
    for r in db.run_days(run["id"]):
        slots = sorted(by_day.get(r["day"], []), key=lambda s: s["start_utc"])
        item = {"date": r["day"], "cutoff_at": parse_iso(r["cutoff_utc"]).astimezone(tz).strftime("%Y-%m-%d %H:%M")}
        if slots:
            item.update(first_start=slots[0]["slot_key"][11:16], last_start=slots[-1]["slot_key"][11:16],
                        slot_minutes=slots[0]["minutes"])
        days.append(item)
    fight = db.fight(run["fight_id"])
    spec = {"version": SPEC_VERSION, "name": run["name"], "content": fight["name"] if fight else "",
            "cutoff_timezone": grid.tz, "days": days}
    if run["mode"] == "availability":
        spec.update(mode="availability", party_size=run["party_size"])
        spec.pop("content")
    return spec
