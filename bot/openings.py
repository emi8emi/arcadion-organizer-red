"""Opening an event for signups: the checks, the announcement, and opening on schedule (`announce.open_at`).

`open_run` is the one place a draft becomes open; /run edit and the scheduled opening both call it.
"""
import logging

import discord

from . import events, retries
from .services import joined, cutoff_of, day_label, find_channel, open_days, server_setting

log = logging.getLogger("raidbot")


ANNOUNCE_COLOR = 0x8E6CEF


async def announcement(ctx, run):
    """The message posted when an event opens: (content, embed, view), as `announce_card.render_card` builds it,
    plus a lyric footer when the server has a lyrics source (/settings set lyrics)."""
    from .announce_card import render_card
    from .lyrics import footer
    content, card, view = render_card(ctx, run)
    lyric = await footer(ctx, run["guild_id"])
    if lyric:
        card.set_footer(text=lyric)
    return content, card, view


async def announce(ctx, run, rows):
    """Post the announcement if the event has an announce channel. Returns a line about it ('' when none)."""
    spec = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    channel_id = (spec.get("announce") or {}).get("channel_id")
    if not channel_id or run["announce_message_id"]:
        return ""
    try:
        await post_announcement(ctx, run, rows, channel_id)
    except OtherServer:
        return f"\n⚠ <#{channel_id}> is not a channel of this server, so I didn't post the announcement there."
    except Exception as e:
        log.warning("could not post the announcement of %s in channel %s", run["name"], channel_id, exc_info=True)
        text = (f"\n⚠ I could not post the announcement in <#{channel_id}>. I need View Channel and Send Messages "
                "there (and Mention Roles to ping).")
        if await retries.add_if_forbidden(ctx, e, "announce", run["id"], guild_id=run["guild_id"],
                                          channel_id=channel_id, payload={"run_id": run["id"]},
                                          what=f"post the opening announcement of **{run['name']}** (I need View "
                                               "Channel, Send Messages and Mention Roles)"):
            text += " I'll post it by myself once I have them."
        return text
    return f"\nAnnounced in <#{channel_id}>."


class OtherServer(Exception):
    """The announce channel (an id typed into an event file) belongs to another server."""


async def post_announcement(ctx, run, rows, channel_id):
    """Post the announcement now (raises what Discord raises, or OtherServer) and remember it, with the card's hash."""
    from .announce_card import card_hash
    channel = await ctx.get_channel(int(channel_id))
    guild = getattr(channel, "guild", None)
    if guild is not None and str(guild.id) != str(run["guild_id"]):
        raise OtherServer(channel_id)
    content, card, view = await announcement(ctx, ctx.db.run(run["id"]))
    message = await channel.send(content, embed=card, **({"view": view} if view else {}),
                                 allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
    ctx.db.set_announce_message(run["id"], message.id)
    ctx.db.set_card_hash(run["id"], card_hash(content, card, view))


@retries.runner("announce")
async def _retry_announce(ctx, payload):
    run = ctx.db.run(payload["run_id"])
    if run is None or run["status"] != "open" or run["announce_message_id"]:
        return None                                       # deleted, closed again, or posted meanwhile
    spec = events.spec_from_run(ctx.db, run, ctx.cfg, ctx.grid)
    channel_id = (spec.get("announce") or {}).get("channel_id")
    if not channel_id:
        return None
    try:
        await post_announcement(ctx, run, ctx.db.run_days(run["id"]), channel_id)
    except OtherServer:
        return None
    return True


async def open_run(ctx, guild_id, run, actor_id=None):
    """Open a draft run. Returns (ok, text); the text is the reply for an organizer."""
    if run["status"] == "open":
        return False, f"**{run['name']}** is already open."
    rows = ctx.db.run_days(run["id"])
    now = ctx.now()
    still_open = [r for r in rows if now < cutoff_of(r)]
    if not still_open:
        return False, ("Every day of this run is already past its cutoff, so nobody could sign up. "
                       "Move a day's cutoff in /run edit first.")
    ctx.db.set_run_status(run["id"], "open")
    ctx.db.log_run(run["id"], actor_id, "open", ctx.now())
    ctx.db.clear_open_at(run["id"])
    closed = len(rows) - len(still_open)
    text = (f"**{run['name']}** is open. Players sign up with /availability; "
            f"{len(still_open)} of {len(rows)} days take signups"
            + (f" ({closed} already closed)" if closed else "")
            + f", the next cutoff is {day_label(still_open[0]['day'])}, "
              f"{discord.utils.format_dt(cutoff_of(still_open[0]), 'F')}.")
    return True, text + await announce(ctx, run, rows)


async def open_scheduled(ctx):
    """Open every draft whose `announce.open_at` has passed. A draft that cannot open (every day is past its cutoff) is left as a draft, `open_at` is cleared so it is not retried every
    minute, and the reminder channel is told. Returns the number opened."""
    opened = 0
    for run in ctx.db.due_scheduled_opens(ctx.now()):
        if not joined(ctx, run["guild_id"]):         # stays scheduled until the bot is in that server
            continue
        ok, text = await open_run(ctx, run["guild_id"], run)
        ctx.db.clear_open_at(run["id"])
        if ok:
            opened += 1
            continue
        channel_id = server_setting(ctx, run["guild_id"], "reminder_channel_id")
        log.warning("could not open %s on schedule: %s", run["name"], text)
        if not channel_id:
            continue
        try:
            channel = await ctx.get_channel(int(channel_id))
            await channel.send(f"⚠ I could not open **{run['name']}** at its scheduled time: {text} "
                               "It is still a draft; fix that and open it in /run edit.")
        except Exception:
            log.warning("could not tell the reminder channel about %s", run["name"], exc_info=True)
    return opened
