"""The guided event form: /run create without a file.

One private message with a live preview and buttons. Nothing is saved until Create; the form only builds an
event spec (bot/events.py) and hands it to `handlers.submit_event`, the same path an uploaded JSON file takes,
so the two can never disagree. The preview is `events.resolve` run on every change: problems show up as soon
as they exist and Create stays disabled until there are none.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from . import events, handlers
from .grid import parse_date
from .services import SHARED_TZ, clock12, et_plain, same_as_et, tz_display

MAX_DAY_OPTIONS = 25
DAY_FIELDS = ("first_start", "last_start", "slot_minutes", "cutoff_at")


@dataclass
class EventDraft:
    name: str = ""
    content: str = ""
    mode: str = "roles"                  # "roles" or "availability" (only collect who can make which slot)
    party_size: str = ""                 # group size of an availability event; "" = the default (8)
    first: object = None                 # the date range as entered; `days` is what is ticked inside it
    last: object = None
    days: list = field(default_factory=list)          # ISO dates
    first_start: str = ""                # defaults for all days; "" = the bot's config
    last_start: str = ""
    slot_minutes: str = ""
    cutoff_time: str = ""
    days_before: str = ""
    cutoff_timezone: str = ""
    channel_id: str = ""
    role_id: str = ""
    message: str = ""
    open_at: str = ""
    overrides: dict = field(default_factory=dict)     # ISO date -> {first_start, last_start, slot_minutes, cutoff_at}

    def range_days(self):
        if self.first is None:
            return []
        return [(self.first + timedelta(days=n)).isoformat() for n in range((self.last - self.first).days + 1)]

    def ready(self):
        return bool(self.name and (self.content or self.mode == "availability") and self.days)

    def to_spec(self):
        spec = {"version": events.SPEC_VERSION, "name": self.name}
        if self.content and self.mode == "roles":
            spec["content"] = self.content
        if self.mode == "availability":
            spec["mode"] = "availability"
            if self.party_size:
                spec["party_size"] = int(self.party_size) if self.party_size.isdigit() else self.party_size
        for key in ("first_start", "last_start", "cutoff_timezone"):
            if getattr(self, key):
                spec[key] = getattr(self, key)
        if self.slot_minutes:
            spec["slot_minutes"] = int(self.slot_minutes) if self.slot_minutes.isdigit() else self.slot_minutes
        bare = self.mode == "availability"           # no cutoff, whatever was typed while it was a raid event
        cutoff = {}
        if self.cutoff_time and not bare:
            cutoff["time"] = self.cutoff_time
        if self.days_before != "" and not bare:
            cutoff["days_before"] = int(self.days_before) if self.days_before.isdigit() else self.days_before
        if cutoff:
            spec["cutoff"] = cutoff
        days = []
        for d in self.days:
            over = {k: v for k, v in (self.overrides.get(d) or {}).items() if not (bare and k == "cutoff_at")}
            days.append(dict(over, date=d) if over else d)
        spec["days"] = days
        announce = {k: v for k, v in (("channel_id", self.channel_id), ("ping_role_id", self.role_id),
                                      ("message", self.message), ("open_at", self.open_at)) if v}
        if announce:
            spec["announce"] = announce
        return spec


def parse_range(text):
    """'2026-11-02 to 2026-11-08', '2026-11-02' or 'today to tomorrow' -> (first, last). Raises ValueError."""
    parts = re.split(r"\s+(?:to|until)\s+|\s*(?:–|—|\.\.)\s*", text.strip(), maxsplit=1)
    first = parse_date(parts[0])
    last = parse_date(parts[1]) if len(parts) > 1 and parts[1].strip() else first
    if last < first:
        raise ValueError("The last day is before the first day.")
    return first, last


def _input(label, value="", placeholder=None, required=False, max_length=40, paragraph=False):
    """A text box for use inside a discord.ui.Label. Discord refuses a label on the TextInput itself (the Label
    holds the text), so `label` is only kept as the first argument to read well at the call site."""
    return discord.ui.TextInput(default=value or None, placeholder=placeholder, required=required,
                                max_length=max_length,
                                style=discord.TextStyle.paragraph if paragraph else discord.TextStyle.short)


STEPS = {"basics": "Basics", "times": "Times", "close": "Signups close", "open": "When & where it opens"}


def _hm12(text):
    """'20:00' -> '8:00 PM'; anything else as typed (the checklist shows it, the problems list explains it)."""
    try:
        return clock12(datetime.strptime(text.strip(), "%H:%M"))
    except ValueError:
        return text


class EventFormView(discord.ui.View):
    """/run create: one private message with a numbered checklist (Basics, Times, Signups close, When & where it
    opens). Each step has defaults; the next step not set yet has the blue button. Nothing is saved until Create."""

    def __init__(self, ctx, user_id):
        super().__init__(timeout=1800)
        self.ctx, self.user_id = ctx, user_id
        self.draft, self.notice = EventDraft(), ""
        self.start_tz = ""                         # the timezone the form started with (the organizer's own)
        self.my_tz = SHARED_TZ                     # the organizer's clock, shown after ET in the preview
        self.visited = set()                       # steps submitted, even with every default kept
        self.days_select = discord.ui.Select(placeholder="Days of the event (untick the ones you skip)", min_values=1,
                                             row=0, options=[discord.SelectOption(label="-", value="none")])
        self.days_select.callback = self.days_chosen
        self.day_edit = discord.ui.Select(placeholder="Change one day (its times or closing time)", min_values=1, row=1,
                                          options=[discord.SelectOption(label="-", value="none")])
        self.day_edit.callback = self.day_picked
        self.step_buttons = {key: FormButton(modal) for key, modal in (
            ("basics", BasicsModal), ("times", TimesModal), ("close", CutoffModal), ("open", AnnounceModal))}
        self.create_button = discord.ui.Button(label="Create event", style=discord.ButtonStyle.success, row=3,
                                               disabled=True)
        self.create_button.callback = self.create
        self.cancel_button = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=3)
        self.cancel_button.callback = self.cancel
        self.tz_button = discord.ui.Button(label="🕒 Your timezone", style=discord.ButtonStyle.secondary, row=3)
        self.tz_button.callback = self.pick_timezone
        self.plan, self.errors = None, []
        self.sync()

    @property
    def form_buttons(self):
        return [b for b in self.step_buttons.values() if b in self.children]

    def _day_label(self, iso):
        return parse_date(iso).strftime("%a %d %b")

    def steps(self):
        """[(key, done, summary)] in order: the steps of this kind of event, whether the organizer set each one, and
        what it holds now."""
        d, g, c = self.draft, self.ctx.grid, self.ctx.cfg
        out = []
        if d.ready():
            kind = d.content if d.mode == "roles" else f"availability only, groups of {d.party_size or 8}"
            when = (d.first.strftime("%a %d %b") if d.first == d.last
                    else f"{d.first:%a %d %b} – {d.last:%a %d %b}")
            n = len(d.days)
            out.append(("basics", True, f"{d.name} · {kind} · {when} ({n} day{'s' if n != 1 else ''})"))
        else:
            out.append(("basics", False, "the name, the type, the fight and the dates"))
        times = bool(d.first_start or d.last_start or d.slot_minutes
                     or any(set(o) - {"cutoff_at"} for o in d.overrides.values()))
        default = "" if times else " (default)"
        summary = (f"parties start from {_hm12(d.first_start or g.day_start)} to {_hm12(d.last_start or g.last_start)} ET, "
                   f"{d.slot_minutes or g.slot_minutes} minutes each")
        changed = sum(bool(set(o) - {"cutoff_at"}) for o in d.overrides.values())
        out.append(("times", times or "times" in self.visited,
                    summary + (f"; {changed} day(s) changed" if changed else "") + default))
        if d.mode != "availability":
            tz = d.cutoff_timezone or c["timezone"]
            close = bool(d.cutoff_time or d.days_before or (d.cutoff_timezone and d.cutoff_timezone != self.start_tz)
                         or any("cutoff_at" in o for o in d.overrides.values()))
            before = d.days_before or str(c["cutoff_days_before"])
            before = {"0": "on the day itself", "1": "the day before each day"}.get(before, f"{before} days before each day")
            out.append(("close", close or "close" in self.visited,
                        f"{_hm12(d.cutoff_time or c['cutoff_time'])} {before}, "
                        + ("ET" if tz == SHARED_TZ else f"{tz_display(tz)} time") + ("" if close else " (default)")))
        if d.channel_id or d.role_id or d.message or d.open_at:
            bits = [f"posted in <#{d.channel_id}>" if d.channel_id else "no sign-up post"]
            if d.role_id:
                bits.append(f"pinging <@&{d.role_id}>")
            if self.plan is not None and self.plan.open_at_utc:
                bits.append(f"opens by itself {et_plain(self.plan.open_at_utc, self.my_tz, dated=True)}")
            else:
                bits.append(f"opens by itself at {d.open_at}" if d.open_at else "you open it with /run edit")
            out.append(("open", True, ", ".join(bits)))
        elif "open" in self.visited:
            out.append(("open", True, "no sign-up post, you open it with /run edit"))
        else:
            out.append(("open", False, "not set. The event stays hidden from players until you open it with /run edit."))
        return out

    def sync(self):
        d = self.draft
        steps = self.steps()
        self.clear_items()
        if d.first is not None:                       # the day menus only once there are dates
            in_range = d.range_days()
            self.days_select.max_values = min(len(in_range), MAX_DAY_OPTIONS)
            self.days_select.options = [discord.SelectOption(label=self._day_label(day), value=day,
                                                             default=day in d.days)
                                        for day in in_range[:MAX_DAY_OPTIONS]]
            self.add_item(self.days_select)
            if d.days:
                self.day_edit.options = [
                    discord.SelectOption(label=self._day_label(day) + (" ✎" if d.overrides.get(day) else ""), value=day)
                    for day in d.days[:MAX_DAY_OPTIONS]]
                self.add_item(self.day_edit)
        following = next((key for key, done, _ in steps if not done), None)
        for n, (key, done, _) in enumerate(steps, 1):
            button = self.step_buttons[key]
            button.label = f"{n} {STEPS[key]}"
            button.style = discord.ButtonStyle.primary if key == following else discord.ButtonStyle.secondary
            self.add_item(button)
        self.add_item(self.create_button)
        self.add_item(self.cancel_button)
        self.add_item(self.tz_button)
        self.plan, self.errors = (None, [])
        if d.ready():
            self.plan, self.errors = events.resolve(d.to_spec(), self.ctx.cfg, self.ctx.grid, self.ctx.db, self.ctx.now())
        self.create_button.disabled = self.plan is None

    def render(self):
        yours = ("ET is your timezone too" if self.my_tz == SHARED_TZ
                 else f"Times show in ET, then yours ({tz_display(self.my_tz)})")
        lines = ["**New event**", "Fill in the steps in order. Each one has defaults you can keep.",
                 "Nothing is saved until you press **Create event**.", f"{yours}: **🕒 Your timezone** changes it.", ""]
        for n, (key, done, summary) in enumerate(self.steps(), 1):
            lines.append(f"{n} {'✅' if done else '⬜'} {STEPS[key]}: {summary}")
        if self.notice:
            lines += ["", self.notice]
        if self.errors:
            lines += ["", "⚠ Fix these before creating it:"] + [f"• {e}" for e in self.errors[:8]]
        elif self.plan is not None:
            lines += [""] + events.fitted_day_lines(self.plan, self.my_tz, 1990 - len("\n".join(lines)) - 2)
        return "\n".join(lines)[:1990]

    async def interaction_check(self, interaction):
        return interaction.user.id == self.user_id

    async def pick_timezone(self, interaction):
        from .panel import organizer_timezone_picker
        await organizer_timezone_picker(self.ctx, interaction, self.timezone_picked)

    async def timezone_picked(self, interaction, notice):
        """Back from the picker: the form follows the organizer's (new) timezone. A closing timezone still at its
        default (the organizer's own) follows too; one they typed in step 3 stays."""
        from .services import user_tz
        new = user_tz(self.ctx, interaction.user.id, interaction.guild_id)
        if new != self.my_tz:
            d = self.draft
            if d.cutoff_timezone in ("", self.start_tz):
                d.cutoff_timezone = self.start_tz = (new if new != self.ctx.cfg["timezone"] else "")
            self.my_tz = new
        self.notice = notice
        await self.redraw(interaction)

    async def redraw(self, interaction):
        self.sync()
        await interaction.response.edit_message(content=self.render(), view=self)

    async def days_chosen(self, interaction):
        chosen = sorted(self.days_select.values)
        self.draft.days = chosen
        self.draft.overrides = {k: v for k, v in self.draft.overrides.items() if k in chosen}
        self.notice = ""
        await self.redraw(interaction)

    async def day_picked(self, interaction):
        await interaction.response.send_modal(DayModal(self, self.day_edit.values[0]))

    async def create(self, interaction):
        await interaction.response.defer()
        if await handlers.submit_event(self.ctx, interaction, self.draft.to_spec()):
            self.stop()
            await interaction.edit_original_response(content="✅ Event created. Details below.", view=None)

    async def cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was created.", view=None)


class FormButton(discord.ui.Button):
    """A step of the checklist: opens its form. The view numbers it and colours the next step blue."""

    def __init__(self, modal):
        super().__init__(label=modal.__name__, style=discord.ButtonStyle.secondary, row=2)
        self.modal = modal

    async def callback(self, interaction):
        await interaction.response.send_modal(self.modal(self.view))


class BasicsModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Name, fight and dates")
        self.owner = view
        d = view.draft
        self.name = _input("Name", d.name, "UWU week 1", required=True, max_length=60)
        fights = view.ctx.db.fights()
        self.content = _input("Fight", d.content, "UWU", max_length=100) if len(fights) > 25 else discord.ui.Select(     # no pages in a form
            min_values=0, max_values=1, required=False,
            options=[discord.SelectOption(label=f["name"][:100], value=f["name"][:100], default=f["name"] == d.content)
                     for f in fights] or [discord.SelectOption(label="No fights known", value="none")])
        shown = "" if d.first is None else (d.first.isoformat() if d.first == d.last
                                            else f"{d.first.isoformat()} to {d.last.isoformat()}")
        self.dates = _input("Dates", shown, "2026-12-28 to 2026-12-31", required=True, max_length=60)
        self.kind = discord.ui.Select(
            min_values=1, max_values=1,
            options=[discord.SelectOption(label="Raid parties with roles", value="roles", default=d.mode == "roles",
                                          description="The bot builds role-balanced parties for the fight."),
                     discord.SelectOption(label="Availability only", value="availability",
                                          default=d.mode == "availability",
                                          description="Just collect who can make which slot (like when2meet).")])
        self.size = _input("Group size", d.party_size, "8", max_length=3)
        self.add_item(discord.ui.Label(text="Name", component=self.name))
        self.add_item(discord.ui.Label(text="Type of event", component=self.kind))
        self.add_item(discord.ui.Label(text="Fight", component=self.content,
                                       description="Raid parties only; leave empty for availability only."))
        self.add_item(discord.ui.Label(text="Dates", component=self.dates,
                                       description="As YYYY-MM-DD: one day, or first to last day. You can untick days after."))
        self.add_item(discord.ui.Label(text="Group size", component=self.size,
                                       description="Availability only: the group size you look for. Empty = 8."))

    async def on_submit(self, interaction):
        v, d = self.owner, self.owner.draft
        d.name = self.name.value.strip()
        if isinstance(self.content, discord.ui.TextInput):
            typed = self.content.value.strip()
            fight = v.ctx.db.find_fight(typed) if typed else None
            d.content = fight["name"] if fight else typed             # an unknown one is reported by the checks below
        else:
            d.content = self.content.values[0] if self.content.values and self.content.values[0] != "none" else ""
        d.mode = self.kind.values[0] if self.kind.values else "roles"
        d.party_size = self.size.value.strip()
        try:
            first, last = parse_range(self.dates.value)
        except ValueError as e:
            v.notice = f"⚠ Dates: {e or 'use YYYY-MM-DD, like 2026-12-28 to 2026-12-31.'} The dates were not changed."
            return await v.redraw(interaction)
        limit = min(v.ctx.cfg["max_run_days"], MAX_DAY_OPTIONS)
        if (last - first).days + 1 > limit:
            v.notice = f"⚠ An event can be at most {limit} days long. The dates were not changed."
            return await v.redraw(interaction)
        if (first, last) != (d.first, d.last):
            d.first, d.last = first, last
            d.days = d.range_days()                                   # a new range starts with every day ticked
            d.overrides = {}
        v.notice = ""
        await v.redraw(interaction)


def _clock_name(tz_name):
    """'ET' or 'Pacific (US) time': the clock a typed time is read on."""
    return "ET" if tz_name == SHARED_TZ else f"{tz_display(tz_name)} time"


def _yours_at_8pm(view):
    """', 5:00 PM for you' (', 10:00 AM the next day for you'): 20:00 ET on the organizer's clock, on the event's
    first day so DST is right; empty for an organizer on ET."""
    day = view.draft.first or view.ctx.now().astimezone(ZoneInfo(SHARED_TZ)).date()
    at = datetime(day.year, day.month, day.day, 20, tzinfo=ZoneInfo(SHARED_TZ))
    if same_as_et(at, view.my_tz):
        return ""
    local = at.astimezone(ZoneInfo(view.my_tz))
    shift = (local.date() - day).days
    when = {1: " the next day", -1: " the day before"}.get(shift, "")
    return f", {clock12(local)}{when} for you"


class TimesModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Party times for every day")
        self.owner = view
        d, g = view.draft, view.ctx.grid
        self.first = _input("First party starts at (ET)", d.first_start, f"{g.day_start}", max_length=5)
        self.last = _input("Last party starts at (ET)", d.last_start, f"{g.last_start}", max_length=5)
        self.minutes = _input("Party length in minutes", d.slot_minutes, f"{g.slot_minutes}", max_length=3)
        for text, item, hint in (("First party starts at (ET)", self.first,
                                  f"24-hour ET: 20:00 is 8:00 PM ET{_yours_at_8pm(view)}. Empty = the default shown."),
                                 ("Last party starts at (ET)", self.last, "The last party starts at this time or earlier."),
                                 ("Party length in minutes", self.minutes, "Empty = the default shown.")):
            self.add_item(discord.ui.Label(text=text, component=item, description=hint))

    async def on_submit(self, interaction):
        d = self.owner.draft
        self.owner.visited.add("times")
        d.first_start, d.last_start, d.slot_minutes = (self.first.value.strip(), self.last.value.strip(),
                                                       self.minutes.value.strip())
        self.owner.notice = ""
        await self.owner.redraw(interaction)


class CutoffModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="When signups close")
        self.owner = view
        d, c = view.draft, view.ctx.cfg
        self.time = _input("Closing time", d.cutoff_time, c["cutoff_time"], max_length=5)
        self.before = _input("How many days before", d.days_before, str(c["cutoff_days_before"]), max_length=1)
        self.tz = _input("Timezone", d.cutoff_timezone, c["timezone"], max_length=40)
        self.add_item(discord.ui.Label(text="Closing time", component=self.time, description="Like 23:59, on the clock of the timezone below. Empty = the default shown."))
        self.add_item(discord.ui.Label(text="How many days before", component=self.before,
                                       description="1 = the evening before, 0 = the day itself."))
        mine = view.my_tz
        hint = ("Empty = ET, your timezone." if same_as_et(view.ctx.now(), mine)
                else f"Starts on yours, {tz_display(mine)}. Empty = ET.")
        self.add_item(discord.ui.Label(text="Timezone", component=self.tz,
                                       description=f"{hint} 🕒 Your timezone changes the default."[:100]))

    async def on_submit(self, interaction):
        d = self.owner.draft
        self.owner.visited.add("close")
        d.cutoff_time, d.days_before, d.cutoff_timezone = (self.time.value.strip(), self.before.value.strip(),
                                                           self.tz.value.strip())
        self.owner.notice = ""
        await self.owner.redraw(interaction)


class DayModal(discord.ui.Modal):
    """One day that differs from the rest: its own party times, party length or exact closing time."""

    def __init__(self, view, day):
        super().__init__(title=f"Change {view._day_label(day)}")
        self.owner, self.day = view, day
        cur = view.draft.overrides.get(day, {})
        d, g = view.draft, view.ctx.grid
        self.items = {
            "first_start": _input("First party starts at", cur.get("first_start", ""), d.first_start or g.day_start, max_length=5),
            "last_start": _input("Last party starts at", cur.get("last_start", ""), d.last_start or g.last_start, max_length=5),
            "slot_minutes": _input("Party length in minutes", str(cur.get("slot_minutes", "")), d.slot_minutes or str(g.slot_minutes), max_length=3),
        }
        if d.mode != "availability":                  # availability events have no closing time
            self.items["cutoff_at"] = _input("Signups close at", cur.get("cutoff_at", ""), "2026-12-30 18:00",
                                             max_length=16)
        labels = {"first_start": "First party starts at (ET)", "last_start": "Last party starts at (ET)",
                  "slot_minutes": "Party length in minutes", "cutoff_at": "Signups close at"}
        hints = {"first_start": "Empty = same as the other days.",
                 "cutoff_at": f"YYYY-MM-DD HH:MM, {_clock_name(d.cutoff_timezone or view.ctx.cfg['timezone'])}. "
                              "Empty = same as the other days."[:100]}
        for key, item in self.items.items():
            self.add_item(discord.ui.Label(text=labels[key], component=item, description=hints.get(key)))

    async def on_submit(self, interaction):
        v = self.owner
        values = {k: i.value.strip() for k, i in self.items.items() if i.value.strip()}
        if "slot_minutes" in values and values["slot_minutes"].isdigit():
            values["slot_minutes"] = int(values["slot_minutes"])
        if values:
            v.draft.overrides[self.day] = values
        else:
            v.draft.overrides.pop(self.day, None)
        v.notice = ""
        await v.redraw(interaction)


class AnnounceModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="When and where signups open")
        self.owner = view
        d = view.draft
        self.channel = discord.ui.ChannelSelect(          # starts on the current choice: emptying it removes it
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1, required=False,
            default_values=[discord.Object(id=int(d.channel_id), type=discord.abc.GuildChannel)] if d.channel_id else [])
        self.role = discord.ui.RoleSelect(min_values=0, max_values=1, required=False,
                                          default_values=[discord.Object(id=int(d.role_id), type=discord.Role)]
                                          if d.role_id else [])
        self.message = _input("Message on the post", d.message, "Anything players should know", max_length=events.MAX_MESSAGE,
                              paragraph=True)
        self.open_at = _input("Open signups at", d.open_at, "2026-12-28 20:00", max_length=16)
        self.add_item(discord.ui.Label(text="Channel for the sign-up post", component=self.channel,
                                       description="The bot posts the event there when it opens. Empty = no post."))
        self.add_item(discord.ui.Label(text="Role to ping", component=self.role, description="Leave empty for no ping."))
        self.add_item(discord.ui.Label(text="Message on the post", component=self.message))
        self.add_item(discord.ui.Label(text="Open signups at", component=self.open_at,
                                       description=(f"As YYYY-MM-DD HH:MM, {tz_display(d.cutoff_timezone or view.ctx.cfg['timezone'])} "
                                                    "time. Empty = you open it with /run edit.")[:100]))

    async def on_submit(self, interaction):
        d = self.owner.draft
        self.owner.visited.add("open")
        d.channel_id = str(self.channel.values[0].id) if self.channel.values else None
        d.role_id = str(self.role.values[0].id) if self.role.values else None
        d.message, d.open_at = self.message.value.strip(), self.open_at.value.strip()
        self.owner.notice = ""
        await self.owner.redraw(interaction)


async def start(ctx, interaction):
    view = EventFormView(ctx, interaction.user.id)
    from .services import user_tz
    mine = user_tz(ctx, interaction.user.id, interaction.guild_id)
    view.my_tz = mine
    if mine != ctx.cfg["timezone"]:                    # typed times (closing, opening) are read in the organizer's own
        view.draft.cutoff_timezone = view.start_tz = mine
        view.sync()
    await interaction.response.send_message(view.render(), view=view, ephemeral=True)
