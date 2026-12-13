"""The announcement card: posted when an event opens, then kept true by editing it (never reposting, which would
ping the role again). Two embeds: the dates card (title and one field per day), then the message card (the
organizer's message, the sign-up line and the lyric footer), with the buttons under both. `render_card` builds it from the database; `refresh_card` edits the message only when the
result changed. A refused edit is retried through bot/retries.py and always re-renders, so a retry never shows an
old state. Its buttons (Sign up, My schedule) are bound to the event and survive restarts."""
import hashlib
import json
import logging
from datetime import timedelta

import discord

from . import events, retries
from .services import joined, cancel_undoable, cutoff_of, day_accepts_signups, day_label, event_phase

log = logging.getLogger("raidbot")

ANNOUNCE_COLOR = 0x8E6CEF
TITLES = {"draft": "signups are open!", "open": "signups are open!", "closed": "signups closed",
          "finished": "finished", "cancelled": "cancelled"}


def channel_of(ctx, run):
    spec = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    return (spec.get("announce") or {}).get("channel_id"), spec


def _day_value(ctx, run, row):
    if row["cancelled_utc"]:
        return "cancelled"
    if ctx.db.day_party_counts(run["id"], row["day"])[1]:
        return "parties posted"
    if day_accepts_signups(ctx, run, row):
        cut = cutoff_of(row)
        return f"closes {discord.utils.format_dt(cut, 'f')}\n({discord.utils.format_dt(cut, 'R')})"
    return "closed"


def render_card(ctx, run, lyric=None):
    """(content, [dates card, message card], view or None). The content is only the role ping (pings inside an
    embed don't notify). The message card is left out when it would be empty (no message, no sign-up line, no
    lyric)."""
    _, spec = channel_of(ctx, run)
    a = spec.get("announce") or {}
    ping = f"<@&{a['ping_role_id']}>" if a.get("ping_role_id") else None
    phase = event_phase(ctx, run)
    rows = ctx.db.run_days(run["id"])
    signups = any(day_accepts_signups(ctx, run, r) for r in rows)
    text = (a.get("message") + "\n\n") if a.get("message") else ""
    if signups:
        text += "➜ Press **📅 Sign up** below (or use /availability). Each day closes at its time above."
    dates = discord.Embed(title=f"{run['name']} — {TITLES[phase]}"[:256], color=ANNOUNCE_COLOR)
    for r in rows[:25]:
        dates.add_field(name=f"📅 {day_label(r['day'])}", value=_day_value(ctx, run, r), inline=True)
    embeds = [dates]
    if text or lyric:
        message = discord.Embed(color=ANNOUNCE_COLOR, description=text.strip()[:4000] or None)
        if lyric:
            message.set_footer(text=lyric)
        embeds.append(message)
    items = []
    if signups:
        items.append(AnnounceButton("signup", run["id"]))
    if phase not in ("finished", "cancelled"):
        items.append(AnnounceButton("sched", run["id"]))
    view = None
    if items:
        view = discord.ui.View(timeout=None)
        for item in items:
            view.add_item(item)
    return ping, embeds, view


def card_hash(content, embeds, view):
    """What the card shows, without the lyric footer (that one is kept as it was posted)."""
    shown = []
    for e in embeds:
        d = e.to_dict()
        d.pop("footer", None)
        if set(d) - {"type", "color", "flags"}:       # a message card holding only the lyric shows nothing else
            shown.append(d)
    buttons = [c.custom_id for c in view.children] if view else []
    return hashlib.sha256(json.dumps([content, shown, buttons], sort_keys=True).encode()).hexdigest()


async def refresh_card(ctx, run):
    """Edit the event's announcement to match the database. Returns True when it was edited."""
    if run is None or not run["announce_message_id"] or not joined(ctx, run["guild_id"]):
        return False
    channel_id, _ = channel_of(ctx, run)
    if not channel_id:
        return False
    content, embeds, view = render_card(ctx, run)
    h = card_hash(content, embeds, view)
    if h == run["card_hash"]:
        return False
    try:
        channel = await ctx.get_channel(int(channel_id))
        message = await channel.fetch_message(int(run["announce_message_id"]))
        lyric = next((e.footer.text for e in getattr(message, "embeds", None) or []     # kept as it was posted
                      if e.footer and e.footer.text), None)
        if lyric:
            content, embeds, view = render_card(ctx, run, lyric)
        await message.edit(content=content, embeds=embeds, view=view)
    except discord.NotFound:
        ctx.db.set_announce_message(run["id"], None)          # deleted by hand: nothing to keep up to date
        return False
    except discord.Forbidden as e:
        await retries.add_if_forbidden(ctx, e, "announce_edit", str(run["id"]), guild_id=run["guild_id"],
                                       channel_id=channel_id, payload={"run_id": run["id"]},
                                       what=f"update the announcement of **{run['name']}**")
        return False
    ctx.db.set_card_hash(run["id"], h)
    return True


@retries.runner("announce_edit")
async def _retry_edit(ctx, payload):
    run = ctx.db.run(payload["run_id"])
    if run is None or not run["announce_message_id"]:
        return None
    await refresh_card(ctx, run)
    run = ctx.db.run(run["id"])
    if not run["announce_message_id"]:
        return None                                       # the message was deleted meanwhile
    return run["card_hash"] == card_hash(*render_card(ctx, run))     # False: still refused, try again later


async def refresh_due_cards(ctx):
    """Minute loop: cards whose state changes by time (a cutoff passed, the last slot ended, an undo window ran
    out). Events whose last slot ended more than a day ago are left alone. Returns the number edited."""
    since, edited = ctx.now() - timedelta(days=1), 0
    for run in ctx.db.announced_runs(since):
        phase = event_phase(ctx, run)
        end = ctx.db.run_last_slot_end(run["id"])
        if phase in ("finished", "cancelled") and not cancel_undoable(ctx, run) and end is not None and end < since:
            continue
        try:
            edited += await refresh_card(ctx, run)
        except Exception:
            log.exception("updating the announcement of run %s failed", run["id"])
    return edited


class AnnounceButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ann:(?P<action>signup|sched):(?P<run>[0-9]+)"):
    LABELS = {"signup": ("📅 Sign up", discord.ButtonStyle.primary), "sched": ("🗓 My schedule", discord.ButtonStyle.secondary)}

    def __init__(self, action, run_id):
        label, style = self.LABELS[action]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"ann:{action}:{run_id}"))
        self.action, self.run_id = action, int(run_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["action"], match["run"])

    async def callback(self, interaction):
        from . import handlers
        ctx = interaction.client.ctx
        if ctx.db.run(self.run_id) is None:
            return await handlers.say(interaction, "This event is gone.")
        if self.action == "signup":
            return await handlers.availability(ctx, interaction, run_id=self.run_id)
        return await handlers.myschedule(ctx, interaction, run_id=self.run_id)
