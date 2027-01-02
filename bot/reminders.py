"""Export reminders: after a day's signup cutoff, nag organizers until someone runs /draft export.

Days the bot is going to solve itself (solver_run) are left out. `due_reminders` decides what to say and is pure (it only
reads the database), so tests can drive it with a fake clock. `send_due_reminders` is the thin part
that talks to Discord.
"""
import logging
from types import SimpleNamespace
from datetime import timedelta

import discord

from . import heatmap
from .db import parse_iso
from .services import joined, day_label, find_channel, server_setting

log = logging.getLogger("raidbot")
_unreachable = set()          # reminder channels already reported as gone, so the log gets one line, not one a minute


def due_reminders(db, now, cfg):
    """Reminders to send right now, as a list of dicts (one per run day).

    A day is due when its cutoff has passed, it has not been exported, and its first slot has not started.
    The first reminder goes out at once; after that one every `reminder_interval_minutes`
    (tracked by last_reminded_utc in the database, so a restart neither repeats nor forgets).
    A day with nobody ready to play gets one notice and no repeats.
    """
    interval = timedelta(minutes=cfg["reminder_interval_minutes"])
    due = []
    # a day that only waits for the host to press Run (no time set) still reminds: organizers can export it meanwhile
    solving = {(q["run_id"], q["day"]) for q in db.solver_requests()
               if q["state"] == "running" or (q["state"] == "waiting" and q["due_utc"])}
    for day in db.reminder_candidates(now):
        if (day["run_id"], day["day"]) in solving:
            continue
        first_slot = db.first_slot_start(day["run_id"], day["day"])
        if first_slot is None or now >= first_slot:
            continue
        last = parse_iso(day["last_reminded_utc"]) if day["last_reminded_utc"] else None
        run = db.run(day["run_id"])
        ready, incomplete, fillable = heatmap.day_summary(db, run, cfg, day["day"])
        if last is not None and (ready == 0 or now - last < interval):
            continue
        due.append({"run_id": day["run_id"], "guild_id": run["guild_id"], "run_name": day["run_name"], "day": day["day"],
                    "ready": ready, "incomplete": incomplete, "fillable": fillable})
    return due


def format_reminder(item, role_id):
    """The message text for one due reminder; `role_id` is that server's organizer role, or None."""
    ping = f"<@&{role_id}> " if role_id else ""
    where = f"**{item['run_name']}**, {day_label(item['day'])}"
    if item["ready"] == 0:
        extra = f" ({item['incomplete']} ticked slots but never set roles or prog)" if item["incomplete"] else ""
        return f"{ping}Signups for {where} closed with nobody ready to play{extra}. Nothing to export."
    extra = f" ({item['incomplete']} more still need roles or prog)" if item["incomplete"] else ""
    return (f"{ping}Signups for {where} closed: {item['ready']} signups{extra}, "
            f"{item['fillable']} slots that could fill. Run `/draft export day:{item['day']}`.")


async def send_due_reminders(ctx, get_channel):
    """Send every due reminder to its own server's reminder channel (/settings; the home server also has the
    bot-wide default). `get_channel` is an async callable returning a channel.

    A server without a reminder channel is skipped and its reminders stay due, so setting the channel later
    sends them. A reminder is marked as sent only after Discord accepted it, so a failure is retried next minute.
    Returns the number sent.
    """
    items = due_reminders(ctx.db, ctx.now(), ctx.cfg)
    sent, channels = 0, {}
    for item in items:
        guild_id = item["guild_id"]
        if not joined(ctx, guild_id):                # stays due, in case the bot is added back
            continue
        channel_id = server_setting(ctx, guild_id, "reminder_channel_id")
        if not channel_id:
            continue
        if guild_id not in channels:
            channels[guild_id] = await find_channel(SimpleNamespace(get_channel=get_channel), channel_id, warn=False)
            if channels[guild_id] is None and (guild_id, channel_id) not in _unreachable:
                _unreachable.add((guild_id, channel_id))
                log.warning("reminder channel %s of server %s was deleted or is not visible; reminders are skipped "
                            "until /settings set reminder_channel (/settings show lists the problem)", channel_id, guild_id)
            elif channels[guild_id] is not None:
                _unreachable.discard((guild_id, channel_id))
        channel = channels[guild_id]
        if channel is None:
            continue
        mentions = discord.AllowedMentions(roles=True, users=False, everyone=False)
        text = format_reminder(item, server_setting(ctx, guild_id, "organizer_role_id"))
        try:
            await channel.send(text, allowed_mentions=mentions)
        except Exception:                                   # missing permission, rate limit, outage
            log.exception("could not send the export reminder for %s %s", item["run_name"], item["day"])
            continue
        ctx.db.mark_reminded(item["run_id"], item["day"], ctx.now())
        sent += 1
    return sent


async def _tell_organizers(ctx, get_channel, text):
    """Post `text` in the reminder channel of every server that runs events here. Returns how many posts went out."""
    guilds = ctx.db.run_guild_ids()
    if ctx.cfg.get("home_guild_id"):
        guilds.add(str(ctx.cfg["home_guild_id"]))
    sent = 0
    for guild_id in sorted(guilds):
        if not joined(ctx, guild_id):
            continue
        channel_id = server_setting(ctx, guild_id, "reminder_channel_id")
        channel = await find_channel(SimpleNamespace(get_channel=get_channel), channel_id, warn=False) if channel_id else None
        if channel is None:
            continue
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
            sent += 1
        except Exception:
            log.exception("could not post the FFLogs notice in server %s", guild_id)
    return sent


async def watch_fflogs(ctx, get_channel):
    """Keep an eye on FFLogs (the client records every call in `service_status`).

    While it keeps failing, try it again every `fflogs_probe_minutes`; when it has failed for `fflogs_alert_minutes`
    tell the organizers once, in the reminder channel; tell them again when it is back. Reached prog then falls back to
    what players report, and /feedback prog shows the FFLogs data as stale."""
    if ctx.fflogs is None:
        return
    st = ctx.db.service_status("fflogs")
    if st is None:
        return
    now = ctx.now()
    if st["fail_since_utc"]:
        if now - parse_iso(st["last_fail_utc"]) >= timedelta(minutes=ctx.cfg.get("fflogs_probe_minutes", 10)):
            try:
                await ctx.fflogs.query("{ rateLimitData { limitPerHour } }", {})
            except Exception:
                pass                                         # the client has recorded the outcome either way
            st = ctx.db.service_status("fflogs")
    if st["fail_since_utc"]:
        if (not st["alerted_utc"] and now - parse_iso(st["fail_since_utc"])
                >= timedelta(minutes=ctx.cfg.get("fflogs_alert_minutes", 60))):
            text = (f"⚠ FFLogs has not been answering since {discord.utils.format_dt(parse_iso(st['fail_since_utc']), 'R')} "
                    f"({st['last_error'] or 'no details'}). Reached prog is not updating: the party's own answers about how "
                    "far they got are used meanwhile, marked as unchecked. I keep trying and will say when it is back.")
            if await _tell_organizers(ctx, get_channel, text):
                ctx.db.mark_service_alerted("fflogs", now)
    elif st["alerted_utc"]:
        if await _tell_organizers(ctx, get_channel, "✅ FFLogs is answering again. Reached prog will update on the next check."):
            ctx.db.mark_service_alerted("fflogs", None)
