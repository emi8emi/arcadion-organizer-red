"""The grid card of an availability event: how many people are free in each slot, one column per day.

Organizers see it privately in /run status (in their own timezone, with a day picker that names who is free) and can
post a live copy in a channel that the minute loop keeps up to date (in the server's timezone).
"""
import hashlib
import json
from collections import defaultdict
from zoneinfo import ZoneInfo

import discord

from .db import parse_iso
from .services import day_label, event_phase, tz_label

MAX_LENGTH = 5800                 # Discord allows 6000 characters per embed; keep room for the "+N more days" field
LEGEND = "🟩 a full group  🟨 half or more  🟥 fewer  ⬛ nobody"


def square(n, size):
    """The cell's color, relative to the group size."""
    if n >= size:
        return "🟩"
    if 2 * n >= size and n:
        return "🟨"
    return "🟥" if n else "⬛"


def zone_name(tz_name):
    """'New York time (ET)', 'Tokyo time'."""
    if tz_name == "America/New_York":
        return "New York time (ET)"
    return f"{tz_name.split('/')[-1].replace('_', ' ')} time"


def local_time(start, ny_day, tz_name):
    """'17:00', or 'Tue 07:00' when the slot falls on another weekday in `tz_name` than its New York day."""
    local = start.astimezone(ZoneInfo(tz_name))
    return (local.strftime("%a ") if local.date().isoformat() != ny_day else "") + local.strftime("%H:%M")


def _counts(ctx, run):
    """({slot_key: [display names]}, number of people who ticked anything), read live."""
    who = defaultdict(list)
    for r in ctx.db.tick_rows(run["id"], snapshots=False):
        who[r["slot_key"]].append(r["display_name"] or f"player {r['discord_id']}")
    people = {r["discord_id"] for r in ctx.db.tick_rows(run["id"], snapshots=False)}
    return who, len(people)


def _days(ctx, run):
    """{New York day: [slot rows]} in order."""
    days = defaultdict(list)
    for s in ctx.db.run_slots(run["id"]):
        days[s["slot_key"][:10]].append(s)
    return dict(sorted(days.items()))


def render(ctx, run, tz_name):
    """The card as an embed."""
    size = run["party_size"] or 8
    who, people = _counts(ctx, run)
    days, now = _days(ctx, run), ctx.now()
    phase = event_phase(ctx, run)
    title = f"{run['name']}: availability" + {"finished": " (finished)", "cancelled": " (cancelled)"}.get(phase, "")
    ranked = sorted(((len(who[s["slot_key"]]), s["start_utc"], s, d) for d, slots in days.items() for s in slots
                     if who.get(s["slot_key"])), key=lambda t: (-t[0], t[1]))[:3]
    lines = [f"{people} people · groups of {size}", f"Times in {zone_name(tz_name)} · {LEGEND}"]
    if ranked:
        lines.append("Best: " + " · ".join(
            f"{day_label(d)} {local_time(parse_iso(s['start_utc']), d, tz_name)} ({n})" for n, _, s, d in ranked))
    embed = discord.Embed(title=title[:256], description="\n".join(lines), colour=discord.Colour.blurple())
    for d, slots in days.items():
        cells = []
        for s in slots:
            start = parse_iso(s["start_utc"])
            n = len(who.get(s["slot_key"], []))
            time = f"`{local_time(start, d, tz_name)}`"
            if start <= now:
                time = f"~~{time}~~"                  # started: kept for the record, no longer pickable
            cells.append(f"{time} {square(n, size)}" + (f" {n}" if n else ""))
        embed.add_field(name=day_label(d), value="\n".join(cells)[:1024], inline=True)
    _fit(embed, len(days))
    return embed


def _fit(embed, n_days):
    """Drop days from the end until the card fits Discord's limit, and say how many are left out."""
    dropped = 0
    while len(embed) > MAX_LENGTH and embed.fields:
        embed.remove_field(len(embed.fields) - 1)
        dropped += 1
    if dropped:
        while embed.fields and len(embed) > MAX_LENGTH - 80:
            embed.remove_field(len(embed.fields) - 1)
            dropped += 1
        embed.add_field(name=f"+{dropped} more days", value="Use /run status day: to see them.", inline=False)


def card_hash(embed):
    """What the card shows, so an unchanged card is not edited again."""
    shown = embed.to_dict()
    shown.pop("timestamp", None)
    return hashlib.sha256(json.dumps(shown, sort_keys=True).encode()).hexdigest()


def who_text(ctx, run, day, tz_name):
    """Who is free in each slot of `day` (slots nobody ticked are left out)."""
    who, _ = _counts(ctx, run)
    lines = [f"**{day_label(day)}**, who is free (times in {zone_name(tz_name)}):"]
    for s in _days(ctx, run).get(day, []):
        names = sorted(who.get(s["slot_key"], []), key=str.lower)
        if names:
            shown = ", ".join(names[:20]) + (f" and {len(names) - 20} more" if len(names) > 20 else "")
            lines.append(f"{local_time(parse_iso(s['start_utc']), day, tz_name)}: {shown}")
    if len(lines) == 1:
        lines.append("Nobody has ticked a slot on that day.")
    return "\n".join(lines)[:1990]


class GridView(discord.ui.View):
    """Private, under the card in /run status: pick a day to see who is free in each of its slots."""

    def __init__(self, ctx, run, user_id, tz_name=None):
        super().__init__(timeout=900)
        self.ctx, self.run_id, self.user_id = ctx, run["id"], user_id
        self.tz_name = tz_name or "America/New_York"
        days = list(_days(ctx, run))[:25]
        self.day_select = discord.ui.Select(placeholder="Who is free on…", min_values=1, max_values=1,
                                            options=[discord.SelectOption(label=day_label(d), value=d) for d in days]
                                            or [discord.SelectOption(label="No days", value="-")],
                                            disabled=not days)
        self.day_select.callback = self.day_picked
        self.add_item(self.day_select)

    async def day_picked(self, interaction):
        run = self.ctx.db.run(self.run_id)
        if run is None:
            return await interaction.response.edit_message(content="This event no longer exists.", embed=None,
                                                           view=None)
        day = self.day_select.values[0]
        for opt in self.day_select.options:
            opt.default = opt.value == day
        await interaction.response.edit_message(content=who_text(self.ctx, run, day, self.tz_name),
                                                embed=render(self.ctx, run, self.tz_name), view=self)
