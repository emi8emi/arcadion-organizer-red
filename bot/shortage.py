"""Before a day's signups close: who else would fill one more party? `missing.py` in the solver's folder works it out in
seconds, the reminder channel gets one message, `shortage_hours` before the cutoff. Nothing is sent when nobody can
help any more (nothing within three people) or when no party is missing anyone.

It uses the host's computer like a solve does, so `/solver` on Manual turns it off.
"""
import logging
from datetime import timedelta

import discord

from . import heatmap
from .db import parse_iso
from .no_party import needs_text
from .services import day_label, find_channel, joined, server_setting
from .solver_io import build_signups
from .solver_run import SolveError, run_script, solver_dir

log = logging.getLogger("raidbot")
TIMEOUT = 300


async def check_due(ctx):
    """Every open day that closes within `shortage_hours` and was not looked at yet. Returns how many messages went out."""
    hours = ctx.cfg.get("shortage_hours") or 0
    if hours <= 0 or ctx.db.solver_settings().mode == "manual" or not (solver_dir(ctx) / "missing.py").is_file():
        return 0
    sent = 0
    for d in ctx.db.shortage_candidates(ctx.now(), ctx.now() + timedelta(hours=hours)):
        if not joined(ctx, d["guild_id"]):
            continue
        channel = await find_channel(ctx, server_setting(ctx, d["guild_id"], "reminder_channel_id"), warn=False)
        if channel is None:                          # stays due: the channel may be set before the day closes
            continue
        try:
            sent += await _check(ctx, d, channel)
        except SolveError as e:
            log.warning("shortage check for %s %s: %s", d["run_name"], d["day"], e)
        except Exception:
            log.exception("shortage check for %s %s failed", d["run_name"], d["day"])
        ctx.db.mark_shortage(d["run_id"], d["day"], ctx.now())       # one try: it is a hint, not worth nagging about
    return sent


async def _check(ctx, d, channel):
    from .handlers import role_helper_ids
    run = ctx.db.run(d["run_id"])
    data, _ = build_signups(ctx.db, run, ctx.cfg, d["day"], ctx.now(), role_helper_ids(ctx, run))
    if not data["players"]:
        return False
    found = await run_script(ctx, "missing.py", data, TIMEOUT)
    if not found["options"] or ctx.now() >= parse_iso(d["cutoff_utc"]):
        return False
    role_id = server_setting(ctx, d["guild_id"], "organizer_role_id")
    incomplete = heatmap.day_summary(ctx.db, run, ctx.cfg, d["day"])[1]
    await channel.send((f"<@&{role_id}> " if role_id else "") + message(d, found, data["slots"], incomplete),
                       allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
    return True


def _who(need):
    """'a main tank (P2 Fresh)', 'a main tank and a caster (P1 Fresh)', 'a main tank (P1 Fresh) and a caster (P2 Nails)'."""
    by_point = {}
    for x in need:
        by_point.setdefault((x["index"], x["name"]), []).append(x["role"])
    return " and ".join(f"{needs_text(roles)} ({name})" for (_, name), roles in sorted(by_point.items()))


def message(d, found, slots, incomplete=0):
    start = {s["id"]: int(parse_iso(s["start"]).timestamp()) for s in slots}
    n = found["parties"]
    closes = int(parse_iso(d["cutoff_utc"]).timestamp())
    lines = [f"**{d['run_name']}**, {day_label(d['day'])}: signups close <t:{closes}:R>. "
             f"{n} part{'y' if n == 1 else 'ies'} can fill so far. One more could run with:"]
    lines += [f"• <t:{start[o['slot']]}:t>: {' or '.join(_who(need) for need in o['needs'])}" for o in found["options"]]
    if incomplete:
        lines.append(f"{incomplete} player{'s' * (incomplete != 1)} picked times but still need{'s' * (incomplete == 1)} "
                     "to set roles or prog.")
    while len("\n".join(lines)) > 1900:              # a server mention still has to fit in front
        lines.pop(-2)
    return "\n".join(lines)
