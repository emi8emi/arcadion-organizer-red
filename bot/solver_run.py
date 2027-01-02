"""The bot runs the solver (../raid-solver/solve.py) when a day's signups close, if the host allows it.

The solver uses the computer the bot runs on, so the host (the bot's owner, or SOLVER_USER_ID) decides, not a server's
organizers. /solver sets the mode: `request` DMs the host and runs when nobody answers in time, `auto` runs right
away, `manual` never starts by itself. The result is a draft like an imported one: organizers still approve it.

`ask()` runs in the minute loop, just before the export reminders (which skip the days waiting here); `run_due()` in a
loop of its own, one day at a time, because a solve takes up to a few minutes. Anything that goes wrong leaves the day
to the organizers: their `/draft export` reminder comes back.
"""
import asyncio
import json
import logging
import re
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import discord

from . import confirmations as cf
from . import draft_view, heatmap, no_party, pairs
from .config import ROOT
from .db import DraftConflict, parse_iso
from .services import day_label, find_channel, joined, server_setting
from .snapshots import ensure_snapshot
from .solver_io import NOT_COUNTED, DraftError, build_signups, import_draft

log = logging.getLogger("raidbot")

MODES = {"auto": "Auto", "request": "Request", "manual": "Manual"}
LATE = timedelta(minutes=5)             # a start time that passed this long ago while the bot was off is asked again
LATER_HOURS = (1, 3, 6)


class SolveError(Exception):
    """The solver did not give a draft; the text says why."""


def solver_dir(ctx):
    path = Path(ctx.cfg.get("solver_dir") or "../raid-solver")
    return path if path.is_absolute() else ROOT / path


def installed(ctx):
    return (solver_dir(ctx) / "solve.py").is_file()


def host_id(ctx):
    found = ctx.cfg.get("solver_user_id") or ctx.owner_id
    return str(found) if found else None


def _candidates(ctx):
    """{(run id, day): run_days row} the solver could run for: signups closed, not exported, no draft or parties yet,
    somebody ready, the first slot still ahead."""
    out = {}
    for d in ctx.db.reminder_candidates(ctx.now()):
        first = ctx.db.first_slot_start(d["run_id"], d["day"])
        if first is None or ctx.now() >= first or any(ctx.db.day_party_counts(d["run_id"], d["day"])):
            continue
        if not joined(ctx, d["guild_id"]):
            continue
        if heatmap.day_summary(ctx.db, ctx.db.run(d["run_id"]), ctx.cfg, d["day"])[0]:
            out[d["run_id"], d["day"]] = d
    return out


# ---------------------------------------------------------------- asking the host

def _what(d):
    return f"**{d['run_name']}**, {day_label(d['day'])}"


def _ts(when):
    return discord.utils.format_dt(when, "t")


def request_text(d, players, due, pairs=0):
    made = f", {pairs} pair{'s' * (pairs != 1)} set" if pairs else ""
    return f"{_what(d)}: signups closed, {players} player{'s' * (players != 1)}{made}.\nRunning the solver at {_ts(due)}."


def request_view(run_id, day, actions=("run", "later", "no")):
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(SolverButton(action, run_id, day))
    return view


async def ask(ctx):
    """Every newly closed day: DM the host (request) or line it up right away (auto). Returns how many days."""
    settings, waiting = ctx.db.solver_settings(), ctx.db.solver_requests()
    if settings.mode == "manual" and not waiting:
        return 0
    days = _candidates(ctx)
    for q in waiting:                                # exported by hand, cancelled, reopened or started meanwhile
        if q["state"] in ("waiting", "manual") and (q["run_id"], q["day"]) not in days:
            ctx.db.drop_solver_request(q["run_id"], q["day"])
    if settings.mode == "manual" or not installed(ctx) or host_id(ctx) is None:
        return 0
    known = {(q["run_id"], q["day"]) for q in waiting if q["state"] != "done"}     # done, but reopened: ask again
    n = 0
    for (run_id, day), d in days.items():
        if (run_id, day) in known:
            continue
        now = ctx.now()
        if settings.mode == "request":
            # never later than the first slot allows: a party nobody hears about in time is no use
            due = min(now + timedelta(minutes=settings.wait_minutes),
                      max(now, ctx.db.first_slot_start(run_id, day) - timedelta(hours=1)))
            ready = heatmap.day_summary(ctx.db, ctx.db.run(run_id), ctx.cfg, day)[0]
            n_pairs = len(pairs.counting(ctx, ctx.db.run(run_id), day))
            try:
                await ctx.send_dm(host_id(ctx), request_text(d, ready, due, n_pairs), request_view(run_id, day))
            except Exception as e:                   # no answer is a yes only if the question arrived
                log.warning("could not DM the host about the solver for %s %s (%s); the day stays manual",
                            d["run_name"], day, e)
                ctx.db.set_solver_request(run_id, day, "manual", now)
                continue
        else:
            due = now
        ctx.db.set_solver_request(run_id, day, "waiting", now, due)
        log.info("solver for %s %s: starts at %s UTC", d["run_name"], day, due.strftime("%m-%d %H:%M"))
        n += 1
    return n


# ---------------------------------------------------------------- running it

def recover(ctx):
    """At start: a solve the last stop cut short is gone; its day is asked about again."""
    for q in ctx.db.solver_requests("running"):
        ctx.db.drop_solver_request(q["run_id"], q["day"])


async def run_due(ctx):
    """Run the solver for every day whose time has come, one after the other. A time that passed while the computer
    was off or asleep is asked about again instead. Returns how many days got a draft."""
    now, seen = ctx.now(), ctx.solver_seen
    was_off = seen is None or now - seen > LATE
    done = 0
    try:
        for q in ctx.db.solver_requests("waiting"):
            if q["due_utc"] is None or parse_iso(q["due_utc"]) > now:
                continue
            if was_off and now - parse_iso(q["due_utc"]) > LATE and ctx.db.solver_settings().mode == "request":
                ctx.db.drop_solver_request(q["run_id"], q["day"])
                continue
            fresh = ctx.db.solver_request(q["run_id"], q["day"])      # stopped while an earlier day was solving?
            if fresh is None or fresh["state"] != "waiting" or fresh["due_utc"] != q["due_utc"]:
                continue
            done += await run_day(ctx, q["run_id"], q["day"])
    finally:
        ctx.solver_seen = ctx.now()
    return done


async def run_day(ctx, run_id, day):
    """Export, solve and import one day, then tell the host and the organizers. True when it has a draft now."""
    d = _candidates(ctx).get((run_id, day))
    if d is None:
        ctx.db.drop_solver_request(run_id, day)
        return False
    ctx.db.set_solver_request(run_id, day, "running", ctx.now())
    try:
        summary = await _solve_day(ctx, ctx.db.run(run_id), day)
    except (SolveError, DraftError, DraftConflict) as e:
        problem = str(e) or "the day already has approved parties."
    except Exception:
        log.exception("running the solver for %s %s failed", d["run_name"], day)
        problem = "something went wrong (see the bot log)."
    else:
        ctx.db.set_solver_request(run_id, day, "done", ctx.now())
        log.info("solver for %s %s: %d parties, %d without one", d["run_name"], day, summary["parties"], summary["no_party"])
        await _dm_host(ctx, result_text(ctx, d, summary), _draft_buttons(d, summary["parties"]))
        await _post_draft(ctx, d, summary["parties"], summary["no_party"])
        return True
    log.warning("solver for %s %s gave no draft: %s", d["run_name"], day, problem)
    ctx.db.set_solver_request(run_id, day, "manual", ctx.now())
    await _dm_host(ctx, f"{_what(d)}: the solver didn't work: {problem}\nIt's back to `/draft export`."[:1990])
    return False


async def _solve_day(ctx, run, day):
    from .handlers import export_dir, role_helper_ids, slug
    ensure_snapshot(ctx, run, day)
    helpers = role_helper_ids(ctx, run)
    data, warnings = build_signups(ctx.db, run, ctx.cfg, day, ctx.now(), helpers)
    if not data["players"]:
        raise SolveError("nobody is ready to play that day.")
    draft = await solve(ctx, data)
    try:                                             # a copy next to the exports, to look at or edit by hand
        name = f"{slug(run['name'])}-{day}"
        (export_dir(ctx) / f"{name}-signups.json").write_text(json.dumps(data, indent=1))
        (export_dir(ctx) / f"{name}-draft.json").write_text(json.dumps(draft, indent=1))
    except OSError as e:
        log.warning("could not save the solver's files: %s", e)
    row = ctx.db.run_day(run["id"], day)             # the solve took a while: did somebody else take the day on?
    if row["cancelled_utc"] or row["exported_utc"] or any(ctx.db.day_party_counts(run["id"], day)):
        raise SolveError("the day was cancelled, exported or got a draft while it ran, so I left that alone.")
    summary = import_draft(ctx.db, run, draft, ctx.cfg, day, ctx.now(), helpers)
    ctx.db.set_export_role_helpers(run["id"], day, helpers)
    ctx.db.mark_exported(run["id"], day, ctx.now())
    cf.after_import(ctx.db, run["id"], day)
    summary["notes"] = [w for w in warnings if w.startswith(("Snapshot taken late", NOT_COUNTED))]
    return summary


async def solve(ctx, data):
    """Run solve.py on `data`. Returns the draft."""
    return await run_script(ctx, "solve.py", data, ctx.cfg.get("solver_timeout_seconds", 1800))


async def run_script(ctx, script, data, timeout):
    """Run one of the solver's scripts on `data` in its own low-priority process; the bot keeps answering. Returns the
    JSON it writes."""
    folder = solver_dir(ctx)
    nice = [shutil.which("nice"), "-n", "19"] if shutil.which("nice") else []
    with tempfile.TemporaryDirectory(prefix="solver-") as tmp:
        src, out = Path(tmp) / "signups.json", Path(tmp) / "out.json"
        src.write_text(json.dumps(data))
        proc = await asyncio.create_subprocess_exec(
            *nice, sys.executable, str(folder / script), str(src), "-o", str(out),
            "--config", str(folder / "config.json"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            text, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            raise SolveError("it took too long, so I stopped it.") from None
        finally:
            if proc.returncode is None:              # timed out, or the bot is stopping
                proc.kill()
                await proc.wait()
        if proc.returncode or not out.is_file():
            log.warning("%s ended with %s:\n%s", script, proc.returncode, text.decode(errors="replace")[-2000:])
            raise SolveError("it stopped with an error (see the bot log).")
        return json.loads(out.read_text())


# ---------------------------------------------------------------- telling people

def _counts(ctx, d, parties, left):
    almost = len(ctx.db.almost_full(d["run_id"], d["day"]))
    return (f"{parties} part{'y' if parties == 1 else 'ies'}" + (f", {almost} almost full" if almost else "")
            + (f", {left} player{'s' * (left != 1)} without one" if left else ""))


def result_text(ctx, d, summary):
    lines = [f"{_what(d)}: {_counts(ctx, d, summary['parties'], summary['no_party'])}.",
             *no_party.organizer_lines(ctx.db, d["run_id"], d["day"]), *(f"⚠ {n}" for n in summary["notes"])]
    return "\n".join(lines)[:1990]


def _draft_buttons(d, parties):
    return draft_view.buttons(d["run_id"], d["day"], ("view", "approve", "files") if parties else ("view", "files"))


async def _dm_host(ctx, text, view=None):
    try:
        await ctx.send_dm(host_id(ctx), text, view)
    except Exception as e:
        log.warning("could not DM the host the solver's result: %s", e)


async def _post_draft(ctx, d, parties, left):
    """One line for the organizers; True when it went out."""
    channel = await find_channel(ctx, server_setting(ctx, d["guild_id"], "reminder_channel_id"), warn=False)
    if channel is None:
        return False
    role_id = server_setting(ctx, d["guild_id"], "organizer_role_id")
    text = f"{f'<@&{role_id}> ' if role_id else ''}Draft ready for {_what(d)}: {_counts(ctx, d, parties, left)}."
    try:
        await channel.send(text, view=_draft_buttons(d, parties),
                           allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
    except Exception:
        log.exception("could not post the draft notice for %s %s", d["run_name"], d["day"])
        return False
    ctx.db.mark_reminded(d["run_id"], d["day"], ctx.now())
    return True


async def remind_drafts(ctx):
    """A draft the solver made and nobody approved: remind the organizers every `reminder_interval_minutes`, until the
    day's first slot."""
    every, sent = timedelta(minutes=ctx.cfg["reminder_interval_minutes"]), 0
    for d in ctx.db.solver_drafts_waiting():
        first = ctx.db.first_slot_start(d["run_id"], d["day"])
        last = parse_iso(d["last_reminded_utc"]) if d["last_reminded_utc"] else None
        if ctx.now() >= first or (last and ctx.now() - last < every) or not joined(ctx, d["guild_id"]):
            continue
        sent += await _post_draft(ctx, d, ctx.db.day_party_counts(d["run_id"], d["day"])[0],
                                  len(ctx.db.no_party_rows(d["run_id"], d["day"])))
    return sent


# ---------------------------------------------------------------- the host's buttons and /solver

LABELS = {"run": ("Run now", "▶", discord.ButtonStyle.success), "later": ("Later", "⏰", discord.ButtonStyle.secondary),
          "no": ("Don't run", "✋", discord.ButtonStyle.danger),
          **{f"h{h}": (f"In {h} hour{'s' * (h != 1)}", None, discord.ButtonStyle.secondary) for h in LATER_HOURS},
          "hold": ("Only when I press Run", None, discord.ButtonStyle.secondary)}


class SolverButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"solver:(?P<action>run|later|no|hold|h\d+):(?P<run>\d+):(?P<day>\d{4}-\d\d-\d\d)"):
    def __init__(self, action, run_id, day):
        label, emoji, style = LABELS[action]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style,
                                           custom_id=f"solver:{action}:{run_id}:{day}"))
        self.action, self.run_id, self.day = action, int(run_id), day

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match, /):
        return cls(match["action"], match["run"], match["day"])

    async def callback(self, interaction):
        await press(interaction.client.ctx, interaction, self.action, self.run_id, self.day)


async def press(ctx, interaction, action, run_id, day):
    if str(interaction.user.id) != host_id(ctx):
        return await interaction.response.send_message("Only the bot's host can decide this.", ephemeral=True)
    d, q = _candidates(ctx).get((run_id, day)), ctx.db.solver_request(run_id, day)
    if q is not None and q["state"] == "running":
        return await interaction.response.edit_message(content=f"{_what_of(ctx, run_id, day)}: it's running now.", view=None)
    if d is None:
        return await interaction.response.edit_message(
            content=f"{_what_of(ctx, run_id, day)}: nothing to run any more (it has a draft, or the day started, "
                    "reopened or was cancelled).", view=None)
    now, first = ctx.now(), ctx.db.first_slot_start(run_id, day)
    if action == "later":
        hours = [f"h{h}" for h in LATER_HOURS if now + timedelta(hours=h) < first]
        return await interaction.response.edit_message(view=request_view(run_id, day, ("run", *hours, "hold", "no")))
    if action == "run":
        ctx.db.set_solver_request(run_id, day, "waiting", now, now)
        ctx.solver_seen = now                        # awake, and the answer is fresh: don't ask again
        text, view = f"{_what(d)}: starting the solver within a minute. I'll send you the result.", None
    elif action == "no":
        ctx.db.set_solver_request(run_id, day, "manual", now)
        text, view = f"{_what(d)}: I won't run it. Changed your mind?", request_view(run_id, day, ("run",))
    elif action == "hold":
        ctx.db.set_solver_request(run_id, day, "waiting", now)
        text, view = f"{_what(d)}: I'll wait until you press Run.", request_view(run_id, day, ("run", "no"))
    else:
        due = now + timedelta(hours=int(action[1:]))
        if due >= first:
            return await interaction.response.send_message("That's after the first slot starts.", ephemeral=True)
        ctx.db.set_solver_request(run_id, day, "waiting", now, due)
        text, view = f"{_what(d)}: running the solver at {_ts(due)}.", request_view(run_id, day)
    await interaction.response.edit_message(content=text, view=view)


def _what_of(ctx, run_id, day):
    run = ctx.db.run(run_id)
    return f"**{run['name']}**, {day_label(day)}" if run else "That event is gone"


async def command(ctx, interaction, mode=None, wait=None):
    """/solver: show or change how the solver starts. Only the host."""
    if str(interaction.user.id) != host_id(ctx):
        return await interaction.response.send_message("Only the bot's host can use this.", ephemeral=True)
    now = ctx.db.solver_settings()
    if mode or wait:
        ctx.db.set_solver_settings(mode or now.mode, wait or now.wait_minutes)
        now = ctx.db.solver_settings()
    lines = [{"auto": "**Auto**: the solver runs as soon as a day's signups close.",
              "request": f"**Request**: I DM you when a day's signups close. No answer in {now.wait_minutes} minutes: "
                         "it runs.",
              "manual": "**Manual**: it never starts by itself. Use `/draft export`."}[now.mode]]
    if not installed(ctx):
        lines.append(f"⚠ I can't find the solver in `{solver_dir(ctx)}`, so every day is manual for now.")
    for q in ctx.db.solver_requests("running") + ctx.db.solver_requests("waiting"):
        when = ("running now" if q["state"] == "running" else
                f"runs at {_ts(parse_iso(q['due_utc']))}" if q["due_utc"] else "waits until you press Run")
        lines.append(f"• {_what_of(ctx, q['run_id'], q['day'])}: {when}")
    await interaction.response.send_message("\n".join(lines)[:1990], ephemeral=True)
