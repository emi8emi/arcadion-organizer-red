"""The grid card of an availability event: how many people are free in each slot, one column per day.

Organizers see it privately in /run status (in their own timezone, with a day picker that names who is free) and can
post a live copy in a channel that the minute loop keeps up to date (in the server's timezone).
"""
import hashlib
import json
import logging
from collections import defaultdict

import discord

from . import retries
from .db import parse_iso
from .services import SHARED_TZ, cancel_undoable, day_label, joined, offset_summary, event_phase, key_clock

MAX_LENGTH = 5800                 # Discord allows 6000 characters per embed; keep room for the "+N more days" field
log = logging.getLogger("raidbot")
LEGEND = "🟩 a full group  🟨 half or more  🟥 fewer  ⬛ nobody"


def square(n, size):
    """The cell's color, relative to the group size."""
    if n >= size:
        return "🟩"
    if 2 * n >= size and n:
        return "🟨"
    return "🟥" if n else "⬛"


def times_line(ctx, run, tz_name, day=None):
    """'Times in ET', with how the reader's clock differs ('your time is ET +5h', per day when daylight saving moves
    it) unless it reads like ET; with `day`, for that day only."""
    points = [(day_label(d), parse_iso(slots[0]["start_utc"])) for d, slots in _days(ctx, run).items()
              if slots and (day is None or d == day)]
    offset = offset_summary(points, tz_name)
    return "Times in ET" + (f" ({offset})" if offset else "")


def et_cell(slot_key):
    """A slot's ET time for a card cell: '5:00 PM' (the description says the times are ET)."""
    return key_clock(slot_key)[:-3]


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
    lines = [f"{people} people · groups of {size}", f"{times_line(ctx, run, tz_name)} · {LEGEND}"]
    if ranked:
        lines.append("Best: " + " · ".join(
            f"{day_label(d)} {key_clock(s['slot_key'])} ({n})" for n, _, s, d in ranked))
    embed = discord.Embed(title=title[:256], description="\n".join(lines), colour=discord.Colour.blurple())
    for d, slots in days.items():
        cells = []
        for s in slots:
            start = parse_iso(s["start_utc"])
            n = len(who.get(s["slot_key"], []))
            time = f"`{et_cell(s['slot_key'])}`"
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
    times = times_line(ctx, run, tz_name, day)
    lines = [f"**{day_label(day)}**, who is free ({times[0].lower()}{times[1:]}):"]
    for s in _days(ctx, run).get(day, []):
        names = sorted(who.get(s["slot_key"], []), key=str.lower)
        if names:
            shown = ", ".join(names[:20]) + (f" and {len(names) - 20} more" if len(names) > 20 else "")
            lines.append(f"{key_clock(s['slot_key'])}: {shown}")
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


# ---------------------------------------------------------------- the live grid in a channel

def _live_tz(ctx, run):
    """The live card is for everyone in the channel: ET, the clock they can name a slot by to each other."""
    return SHARED_TZ


async def post_live(ctx, run, channel_id):
    """Post the live grid card in `channel_id` and remember it. Returns the reply for the organizer."""
    channel = await ctx.get_channel(int(channel_id))
    if channel is None:
        return f"I can't find <#{channel_id}>."
    guild = getattr(channel, "guild", None)
    if guild is not None and str(guild.id) != str(run["guild_id"]):
        return f"<#{channel_id}> is not a channel of this server."
    if run["grid_message_id"]:
        await stop_live(ctx, run)                   # one live grid per event: moving it removes the old one
        run = ctx.db.run(run["id"])
    embed = render(ctx, run, _live_tz(ctx, run))
    try:
        message = await channel.send(embed=embed)
    except discord.Forbidden:
        return f"I can't post in <#{channel_id}>: I'm missing a permission there (View Channel, Send Messages, Embed Links)."
    ctx.db.set_live_grid(run["id"], channel_id, message.id, card_hash(embed))
    return f"Live grid posted in <#{channel_id}>. It updates itself within a minute of any change."


async def stop_live(ctx, run):
    """Delete the live grid card and stop updating it. Returns the reply for the organizer."""
    channel_id, message_id = run["grid_channel_id"], run["grid_message_id"]
    ctx.db.set_live_grid(run["id"], None, None)
    if not message_id:
        return "There is no live grid to stop."
    try:
        channel = await ctx.get_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
        await message.delete()
    except (discord.NotFound, discord.Forbidden, AttributeError):
        return "Live grid stopped. I couldn't delete its message, so remove it by hand if it's still there."
    return "Live grid stopped and its message deleted."


def _done(ctx, run):
    """After this update the card stops: the event is over, or cancelled for good."""
    phase = event_phase(ctx, run)
    return phase == "finished" or (phase == "cancelled" and not cancel_undoable(ctx, run))


async def refresh_live(ctx, run, retrying=False):
    """Edit the live card when what it shows changed. Returns True when it was edited."""
    if run is None or not run["grid_message_id"] or not joined(ctx, run["guild_id"]):
        return False
    if not retrying and ctx.db.retry("grid_edit", str(run["id"])) is not None:
        return False                                  # refused before: its retry tries again (and gives up in time)
    embed = render(ctx, run, _live_tz(ctx, run))
    h = card_hash(embed)
    if h == run["grid_hash"]:
        if _done(ctx, run):
            ctx.db.set_live_grid(run["id"], None, None)
        return False
    try:
        channel = await ctx.get_channel(int(run["grid_channel_id"]))
        message = await channel.fetch_message(int(run["grid_message_id"]))
        await message.edit(embed=embed)
    except discord.NotFound:
        ctx.db.set_live_grid(run["id"], None, None)        # deleted by hand: nothing to keep up to date
        return False
    except discord.Forbidden as e:
        await retries.add_if_forbidden(ctx, e, "grid_edit", str(run["id"]), guild_id=run["guild_id"],
                                       channel_id=run["grid_channel_id"], payload={"run_id": run["id"]},
                                       what=f"update the live grid of **{run['name']}**")
        return False
    if _done(ctx, run):
        ctx.db.set_live_grid(run["id"], None, None)        # its last update: finished or cancelled
    else:
        ctx.db.set_grid_hash(run["id"], h)
    return True


async def refresh_live_grids(ctx):
    """Minute loop: bring every live grid card up to date. Returns the number edited."""
    edited = 0
    for run in ctx.db.live_grid_runs():
        try:
            edited += await refresh_live(ctx, run)
        except Exception:
            log.exception("updating the live grid of run %s failed", run["id"])
    return edited


@retries.runner("grid_edit")
async def _retry_edit(ctx, payload):
    run = ctx.db.run(payload["run_id"])
    if run is None or not run["grid_message_id"]:
        return None
    await refresh_live(ctx, run, retrying=True)
    run = ctx.db.run(run["id"])
    if not run["grid_message_id"]:
        return True                                      # its last update went out, or the message was deleted
    return run["grid_hash"] == card_hash(render(ctx, run, _live_tz(ctx, run)))    # False: still refused
