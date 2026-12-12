"""Player confirmations: "are you coming?" for draft and approved parties.

Before approval the organizer runs /draft confirm and the bot posts one message per slot in the parties channel
pinging that slot's members. After approval the same kind of message goes into each party's thread for whoever has not
confirmed, and again shortly before the slot. Each message has two buttons (see confirm_views.py): Confirm, and
Can't make it, which asks for a reason (default: unavailable at that slot) and unticks the slot or day so the next
export, solver run and /draft import can fill the party.

Rows are per (slot, player), not per party, so a new draft keeps the confirmations of everyone still seated in the
same slot. Messages are best effort: a Discord failure is logged or returned, the database change stays.
"""
import logging
from datetime import timedelta

import discord

from .config import ROLES, role_label
from .db import iso, parse_iso
from . import retries
from .services import server_setting
from .votes import slot_end

log = logging.getLogger("raidbot")

CANCEL_REASONS = {"slot": "Unavailable at this slot", "day": "Unavailable the whole day",
                  "role": "Don't want this role or party", "other": "Other (write the reason)"}
DEFAULT_CANCEL = "slot"
MARKS = {"confirmed": "✅", "pending": "⏳", "declined": "❌", None: "▫️"}


def cancel_label(code, text=None):
    label = CANCEL_REASONS.get(code, code or "")
    return f"{label}: {text}" if text else label


# ---------------------------------------------------------------- database

def get_slot(db, slot_id):
    return db.conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()


def slot_parties(db, slot_id, statuses=("draft", "confirmed", "done")):
    """[(party row, [member rows])] of the slot, in party order."""
    marks = ",".join("?" for _ in statuses)
    rows = db.conn.execute(f"SELECT * FROM parties WHERE slot_id = ? AND status IN ({marks}) ORDER BY party_index",
                           (slot_id, *statuses)).fetchall()
    return [(p, db.party_members(p["id"])) for p in rows]


def member_ids(db, slot_id, statuses=("draft", "confirmed", "done")):
    return [m["discord_id"] for _, ms in slot_parties(db, slot_id, statuses) for m in ms]


def statuses(db, slot_id):
    """{discord_id: confirmations row} for the slot."""
    return {r["discord_id"]: r for r in db.conn.execute(
        "SELECT * FROM confirmations WHERE slot_id = ?", (slot_id,))}


def request(db, run_id, slot_id, ids, now):
    """Make sure every id has a row. Missing rows become pending; confirmed and declined ones are kept.
    Returns the ids whose status is pending afterwards (the ones worth pinging)."""
    have = statuses(db, slot_id)
    with db.conn:
        for did in ids:
            if did not in have:
                db.conn.execute("INSERT INTO confirmations (run_id, slot_id, discord_id, status, requested_utc) "
                                "VALUES (?, ?, ?, 'pending', ?)", (run_id, slot_id, did, iso(now)))
    after = statuses(db, slot_id)
    return [d for d in ids if after[d]["status"] == "pending"]


def answer(db, run_id, slot_id, discord_id, status, now, code=None, text=None):
    with db.conn:
        cur = db.conn.execute(
            """UPDATE confirmations SET status = ?, answered_utc = ?, reason_code = ?, reason_text = ?
               WHERE run_id = ? AND slot_id = ? AND discord_id = ?""",
            (status, iso(now), code, text, run_id, slot_id, discord_id))
        if cur.rowcount == 0:
            db.conn.execute(
                """INSERT INTO confirmations (run_id, slot_id, discord_id, status, requested_utc, answered_utc,
                                              reason_code, reason_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, slot_id, discord_id, status, iso(now), iso(now), code, text))


def after_import(db, run_id, day):
    """A new draft was stored for `day`: forget declines (the solver has had its say) and the rows of players who
    are no longer seated in that slot. Confirmations of players still seated in the same slot are kept."""
    for slot in db.slots_on(run_id, day):
        seated = set(member_ids(db, slot["id"]))
        with db.conn:
            for did, row in statuses(db, slot["id"]).items():
                if row["status"] == "declined" or did not in seated:
                    db.conn.execute("DELETE FROM confirmations WHERE slot_id = ? AND discord_id = ?",
                                    (slot["id"], did))


def prompt_rows(db, slot_id):
    return {r["kind"]: r for r in db.conn.execute("SELECT * FROM confirm_prompts WHERE slot_id = ?", (slot_id,))}


def save_prompt(db, slot_id, kind, channel_id, message_id, now, reminded=False):
    old = prompt_rows(db, slot_id).get(kind)
    reminded_utc = iso(now) if reminded else (old["reminded_utc"] if old else None)
    with db.conn:
        db.conn.execute("INSERT INTO confirm_prompts (slot_id, kind, channel_id, message_id, posted_utc, "
                        "reminded_utc) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (slot_id, kind) DO UPDATE SET "
                        "channel_id = excluded.channel_id, message_id = excluded.message_id, "
                        "posted_utc = excluded.posted_utc, reminded_utc = excluded.reminded_utc",
                        (slot_id, kind, str(channel_id), str(message_id), iso(now), reminded_utc))


def counts(db, slot_id, ids):
    """{'confirmed': n, 'pending': n, 'declined': n, 'unasked': n} over `ids`."""
    have = statuses(db, slot_id)
    out = {"confirmed": 0, "pending": 0, "declined": 0, "unasked": 0}
    for did in ids:
        out[have[did]["status"] if did in have else "unasked"] += 1
    return out


# ---------------------------------------------------------------- declining

def apply_decline(db, run, slot, discord_id, code, text, now):
    """Record the decline and change the signup so the next solver run can fill the seat.

    slot / other: untick this slot. day: untick every slot of that day. role: ticks are left alone.
    Returns a sentence for the player saying what changed."""
    if code not in CANCEL_REASONS:
        raise ValueError(f"unknown reason {code!r}")
    text = (text or "").strip()[:300] or None
    answer(db, run["id"], slot["id"], discord_id, "declined", now, code, text)
    day = slot["slot_key"][:10]
    keys = [k for k in db.ticked_keys(run["id"], discord_id) if k[:10] == day]
    if code in ("slot", "other"):
        db.set_day_availability(run["id"], discord_id, day, [k for k in keys if k != slot["slot_key"]])
        return "I removed this slot from your signup."
    if code == "day":
        db.set_day_availability(run["id"], discord_id, day, [])
        return "I removed every slot of that day from your signup."
    return "Your signup is unchanged; I told the organizers."


# ---------------------------------------------------------------- the messages

def _no_ping(ids=()):
    return discord.AllowedMentions(users=[discord.Object(id=int(i)) for i in ids], roles=False, everyone=False)


def prompt_text(ctx, run, slot, ask=None, reminder=False, party_ids=None):
    """The text of a confirmation message: every member with a mark. `ask` is the headline sentence.
    `party_ids` limits it to those parties (a party's own thread shows only that party)."""
    db = ctx.db
    start = parse_iso(slot["start_utc"])
    parties = slot_parties(db, slot["id"])
    if party_ids is not None:
        parties = [(p, ms) for p, ms in parties if p["id"] in party_ids]
    approved = any(p["status"] != "draft" for p, _ in parties)
    have = statuses(db, slot["id"])
    when = f"{discord.utils.format_dt(start, 'F')} ({discord.utils.format_dt(start, 'R')})"
    if ask is None:
        if reminder:
            ask = "The slot starts soon. Please confirm if you have not yet:"
        elif approved:
            ask = "Your party is set. Please confirm that you will be there:"
        else:
            ask = "Draft parties are ready. Are you in? Please confirm:"
    lines = [
        "---",
        f"**{run['name']}** · {when}",
        ask
    ]
    order = {r: i for i, r in enumerate(ROLES)}
    for party, members in parties:
        lines.append(f"**Party {party['party_index'] + 1}**")
        for m in sorted(members, key=lambda m: (order[m["role"]], m["discord_id"])):
            row = have.get(m["discord_id"])
            note = f" · {cancel_label(row['reason_code'], row['reason_text'])}" if row and row["status"] == "declined" else ""
            lines.append(f"{MARKS[row['status'] if row else None]} <@{m['discord_id']}> {role_label(m['role'])}{note}")
        if party["status"] != "draft":                      # seats filled from Party Finder, and open seats
            pf = db.party_pf(party["id"])
            lines += [f"🎮 Party Finder · {role_label(x['role'])}" + (f" · {x['name']}" if x["name"] else "") for x in pf]
            gap = sum(ctx.cfg["party"].values()) - len(members) - len(pf)
            if gap > 0:
                lines.append(f"⚠ Short by {gap}: still needs a player")
    lines.append("✅ confirmed · ⏳ waiting · ❌ can't make it" + (" · ▫️ not asked yet" if not approved else ""))
    return "\n".join(lines)[:1990]


async def _channel(ctx, channel_id):
    if ctx.get_channel is None or not channel_id:
        return None
    try:
        return await ctx.get_channel(int(channel_id))
    except Exception:
        log.exception("could not open channel %s", channel_id)
        return None


async def _forget(ctx, row):
    """Delete an old prompt message (best effort) so a slot has one live prompt."""
    chan = await _channel(ctx, row["channel_id"])
    if chan is None:
        return
    try:
        await chan.get_partial_message(int(row["message_id"])).delete()
    except Exception:
        log.info("could not delete the old confirmation message %s", row["message_id"])


async def refresh_prompts(ctx, slot_id):
    """Rewrite the live prompt messages of the slot from the database. Returns a list of problems (usually empty)."""
    from .confirm_views import ConfirmView
    slot = get_slot(ctx.db, slot_id)
    if slot is None:
        return []
    run = ctx.db.run(slot["run_id"])
    problems = []
    rows = [(kind, row, legacy_ids(ctx.db, slot_id) if kind == "thread" else None)
            for kind, row in prompt_rows(ctx.db, slot_id).items()]
    rows += [("party", row, {row["party_id"]}) for row in ctx.db.party_prompts_of_slot(slot_id)]
    for kind, row, party_ids in rows:
        chan = await _channel(ctx, row["channel_id"])
        if chan is None:
            problems.append(f"I could not find the {kind} confirmation message to update.")
            continue
        try:
            await chan.get_partial_message(int(row["message_id"])).edit(
                content=prompt_text(ctx, run, slot, party_ids=party_ids), view=ConfirmView(slot_id),
                allowed_mentions=_no_ping())
        except Exception as e:
            log.exception("could not edit the confirmation message of slot %s", slot_id)
            problems.append(f"Could not update the {kind} confirmation message ({e}).")
    return problems


def legacy_ids(db, slot_id):
    """Approved parties of the slot without an own thread (posted before per-party threads): they use the slot's."""
    return {p["id"] for p, _ in slot_parties(db, slot_id, ("confirmed", "done")) if not p["thread_id"]}


async def _post_prompt(ctx, run, slot, kind, destination, ping, *, reminder=False, ask=None, party_ids=None):
    """Send a fresh prompt (pinging `ping`), drop the old one and remember the new one. Raises on Discord errors."""
    from .confirm_views import ConfirmView
    old = prompt_rows(ctx.db, slot["id"]).get(kind)
    msg = await destination.send(prompt_text(ctx, run, slot, ask=ask, reminder=reminder, party_ids=party_ids),
                                 allowed_mentions=_no_ping(ping), view=ConfirmView(slot["id"]))
    if old:
        await _forget(ctx, old)
    save_prompt(ctx.db, slot["id"], kind, destination.id, msg.id, ctx.now(), reminded=reminder)
    return msg


async def post_draft_prompts(ctx, run, day, channel):
    """/draft confirm: one message per slot of the day with draft parties, pinging whoever has not answered.
    Returns (slots asked, players pinged, errors)."""
    asked, pinged, errors = 0, 0, []
    for slot in ctx.db.slots_on(run["id"], day):
        ids = member_ids(ctx.db, slot["id"], ("draft",))
        if not ids:
            continue
        ping = request(ctx.db, run["id"], slot["id"], ids, ctx.now())
        try:
            if ping or not prompt_rows(ctx.db, slot["id"]).get("draft"):
                await _post_prompt(ctx, run, slot, "draft", channel, ping)
                asked += 1
                pinged += len(ping)
            else:
                errors += await refresh_prompts(ctx, slot["id"])
        except Exception as e:
            log.exception("could not post the confirmation request for slot %s", slot["slot_key"])
            errors.append(f"{slot['slot_key']}: {e}")
    return asked, pinged, errors


async def thread_prompt(ctx, slot_id, *, ping=None, reminder=False):
    """Approved parties: ask the members who have not confirmed, in their party's thread (parties posted before
    per-party threads: in the slot's thread). `ping` overrides who is pinged. Returns an error text or ''. Posts
    nothing where everyone has confirmed (a live prompt is refreshed)."""
    db = ctx.db
    slot = get_slot(db, slot_id)
    if slot is None:
        return ""
    run = db.run(slot["run_id"])
    errors, stale = [], False                           # stale: a live prompt nobody was pinged on needs a refresh
    for party, members in slot_parties(db, slot_id, ("confirmed", "done")):
        if party["thread_id"]:
            err, refresh = await _party_prompt(ctx, run, slot, party, members, ping=ping, reminder=reminder)
            errors.append(err)
            stale = stale or refresh
    err, refresh = await _slot_thread_prompt(ctx, run, slot, ping=ping, reminder=reminder)
    errors.append(err)
    if stale or refresh:                                # once for the whole slot, not once per party
        errors += await refresh_prompts(ctx, slot_id)
    if not any(errors):
        db.forget_retry("thread_prompt", slot_id)       # asked now: a stored retry would ask (and ping) again
    return "; ".join(e for e in errors if e)


async def party_prompt(ctx, run, slot, party, members, *, ping=None, reminder=False):
    """Ask one party's members in its own thread. Returns an error text or ''."""
    err, refresh = await _party_prompt(ctx, run, slot, party, members, ping=ping, reminder=reminder)
    if refresh:
        return "; ".join(await refresh_prompts(ctx, slot["id"]))
    return err


async def _party_prompt(ctx, run, slot, party, members, *, ping=None, reminder=False):
    """(error text or '', whether the slot's prompts need a refresh because this one was not reposted)."""
    from .confirm_views import ConfirmView
    db = ctx.db
    ids = [m["discord_id"] for m in members]
    pending = request(db, run["id"], slot["id"], ids, ctx.now())
    who = pending if ping is None else [u for u in ping if u in ids]
    old = db.party_prompt(party["id"])
    n = party["party_index"] + 1
    if not who:
        return "", old is not None
    thread = await _channel(ctx, party["thread_id"])
    if thread is None:
        return f"I could not find party {n}'s thread to ask for confirmations.", False
    try:
        msg = await thread.send(prompt_text(ctx, run, slot, reminder=reminder, party_ids={party["id"]}),
                                allowed_mentions=_no_ping(who), view=ConfirmView(slot["id"]))
    except Exception as e:
        log.exception("could not post the confirmation request in thread %s", party["thread_id"])
        text = f"Could not ask for confirmations in party {n}'s thread ({e})."
        if await _retry_prompt(ctx, e, run, slot, thread, ping, f"ask party {n} to confirm"):
            text += " I'll ask by myself once I have the permission."
        return text, False
    if old:
        await _forget(ctx, old)
    db.save_party_prompt(party["id"], thread.id, msg.id, ctx.now(), reminded=reminder)
    return "", False


async def _slot_thread_prompt(ctx, run, slot, *, ping=None, reminder=False):
    """The old shared slot thread, for the parties that have no own thread. Returns (error or '', needs refresh)."""
    db, asked = ctx.db, ping
    legacy = legacy_ids(db, slot["id"])
    if not legacy or not slot["thread_id"]:
        return "", False
    ids = [m["discord_id"] for p, ms in slot_parties(db, slot["id"], ("confirmed", "done")) if p["id"] in legacy
           for m in ms]
    pending = request(db, run["id"], slot["id"], ids, ctx.now())
    ping = pending if ping is None else [u for u in ping if u in ids]
    if not ping:
        return "", bool(prompt_rows(db, slot["id"]).get("thread"))
    thread = await _channel(ctx, slot["thread_id"])
    if thread is None:
        return "I could not find the slot's thread to ask for confirmations.", False
    try:
        await _post_prompt(ctx, run, slot, "thread", thread, ping, reminder=reminder, party_ids=legacy)
    except Exception as e:
        log.exception("could not post the confirmation request in thread %s", slot["thread_id"])
        text = f"Could not ask for confirmations in the thread ({e})."
        if await _retry_prompt(ctx, e, run, slot, thread, asked, "ask the slot's players to confirm"):
            text += " I'll ask by myself once I have the permission."
        return text, False
    return "", False


async def _retry_prompt(ctx, error, run, slot, thread, ping, what):
    return await retries.add_if_forbidden(
        ctx, error, "thread_prompt", slot["id"], guild_id=run["guild_id"],
        channel_id=retries.channel_of(thread), payload={"slot_id": slot["id"], "ping": ping},
        what=f"{what} for {slot['slot_key'][:10]} {slot['slot_key'][11:16]} ET in **{run['name']}** "
             "(I need Send Messages in Threads)")


@retries.runner("thread_prompt")
async def _retry_thread_prompt(ctx, payload):
    slot = get_slot(ctx.db, payload["slot_id"])
    if slot is None or slot_end(slot) <= ctx.now():
        return None                                     # deleted, or over: no point asking any more
    err = await thread_prompt(ctx, slot["id"], ping=payload.get("ping"))
    return None if err else True                        # refused again: counted by add(); anything else: give up


async def send_confirmation_reminders(ctx):
    """Minute loop: approved parties starting within `confirm_reminder_hours` get one reminder in their thread
    for the members who still have not confirmed. Returns the number of reminders sent."""
    now, sent = ctx.now(), 0
    db = ctx.db
    window = timedelta(hours=ctx.cfg.get("confirm_reminder_hours", 3))
    rows = db.conn.execute(
        """SELECT DISTINCT s.id, s.start_utc FROM slots s JOIN parties p ON p.slot_id = s.id
           WHERE p.status = 'confirmed' AND (s.thread_id IS NOT NULL OR p.thread_id IS NOT NULL)
             AND NOT EXISTS (SELECT 1 FROM run_days d WHERE d.run_id = s.run_id
                             AND d.day = substr(s.slot_key, 1, 10) AND d.cancelled_utc IS NOT NULL)
           ORDER BY s.start_utc, s.id""").fetchall()
    for r in rows:
        if not (now < parse_iso(r["start_utc"]) <= now + window):
            continue
        slot = get_slot(db, r["id"])
        run = db.run(slot["run_id"])
        have = statuses(db, slot["id"])

        def waiting(members):
            return [m["discord_id"] for m in members
                    if (have.get(m["discord_id"]) or {"status": "pending"})["status"] == "pending"]
        parties = slot_parties(db, slot["id"], ("confirmed",))
        for party, members in parties:
            if not party["thread_id"] or not waiting(members):
                continue
            row = db.party_prompt(party["id"])
            if row and row["reminded_utc"]:
                continue
            with retries.covered():                     # refused: this loop tries again next minute
                err = await party_prompt(ctx, run, slot, party, members, reminder=True)
            if not err:
                sent += 1
        legacy = legacy_ids(db, slot["id"])
        prompt = prompt_rows(db, slot["id"]).get("thread")
        if (slot["thread_id"] and not (prompt and prompt["reminded_utc"])
                and any(waiting(ms) for p, ms in parties if p["id"] in legacy)):
            with retries.covered():
                err, _ = await _slot_thread_prompt(ctx, run, slot, reminder=True)
            if not err:
                sent += 1
    return sent


async def notify_decline(ctx, channel, run, slot, discord_id, code, text, approved):
    """Tell the organizers (a role ping if one is set) that someone declined. Best effort."""
    if channel is None:
        return
    role_id = server_setting(ctx, run["guild_id"], "organizer_role_id")
    ping = f"<@&{role_id}> " if role_id else ""
    what = ("Organizers: swap them out with **Edit composition** on their party."
            if approved else "Re-export, run the solver and /draft import to refill the party.")
    allowed = discord.AllowedMentions(users=False, everyone=False,
                                      roles=[discord.Object(id=int(role_id))] if role_id else False)
    try:
        await channel.send(f"{ping}<@{discord_id}> can't make it: {cancel_label(code, text)}. {what}",
                           allowed_mentions=allowed)
    except Exception:
        log.exception("could not tell the organizers about a decline")


def thread_url(run, thread_id):
    """Link to a thread (a party's, see db.party_thread_id), or None when there is none yet."""
    if not thread_id:
        return None
    return f"https://discord.com/channels/{run['guild_id']}/{thread_id}"


def confirmation_dm_text(db, run, slot, discord_id):
    """What a player is DMed after confirming: which party, their role, when, and where the thread is."""
    start = parse_iso(slot["start_utc"])
    where, thread_id = "", None
    for party, members in slot_parties(db, slot["id"]):
        mine = next((m for m in members if str(m["discord_id"]) == str(discord_id)), None)
        if mine:
            where = f"**Party {party['party_index'] + 1}** as {role_label(mine['role'])}"
            thread_id = db.party_thread_id(party) if party["status"] != "draft" else None
            break
    lines = [f"✅ You're confirmed for **{run['name']}**" + (f": {where}." if where else "."),
             f"When: {discord.utils.format_dt(start, 'F')} ({discord.utils.format_dt(start, 'R')})"]
    url = thread_url(run, thread_id)
    lines.append(f"Party thread: {url}" if url else
                 "The party thread does not exist yet: it is created when the organizers approve the parties.")
    return "\n".join(lines)


async def dm_confirmation(ctx, user, run, slot):
    """DM the player. Best effort: closed DMs or a Discord error return False, nothing else changes."""
    try:
        await user.send(confirmation_dm_text(ctx.db, run, slot, user.id))
        return True
    except Exception as e:
        log.info("could not DM %s about slot %s: %s", getattr(user, "id", "?"), slot["id"], e)
        return False


def is_over(slot, now):
    return slot_end(slot) <= now


async def nudge_slot(ctx, slot_id):
    """Ping the members of a slot who have not answered. Approved parties: in their party threads. Draft parties:
    in the parties channel. Returns a sentence for the organizer."""
    db = ctx.db
    slot = get_slot(db, slot_id)
    run = db.run(slot["run_id"])
    parties = slot_parties(db, slot_id)
    if not parties:
        return "That slot has no parties."
    if any(p["status"] != "draft" for p, _ in parties):
        err = await thread_prompt(ctx, slot_id)
        return err or "Asked the unconfirmed players in their party threads (nobody is pinged when all have confirmed)."
    channel_id = server_setting(ctx, run["guild_id"], "parties_channel_id")
    channel = await _channel(ctx, channel_id)
    if channel is None:
        return "No parties channel is set or I could not find it (/settings set)."
    ping = request(db, run["id"], slot_id, member_ids(db, slot_id, ("draft",)), ctx.now())
    if not ping:
        return "Nobody is waiting: everyone has answered."
    try:
        await _post_prompt(ctx, run, slot, "draft", channel, ping)
    except Exception as e:
        log.exception("could not nudge slot %s", slot_id)
        return f"Could not post in the parties channel ({e})."
    return f"Pinged {len(ping)} player(s) in the parties channel."
