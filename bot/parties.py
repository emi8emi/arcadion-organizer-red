"""Logic for approved parties: ending them, swapping members, the JSON round trip.

No Discord buttons here (see party_views.py); everything that needs the bot goes through `ctx.get_channel`.
Notices and message edits are best effort: a failure is returned or logged, the database change stays.
"""
import json
import logging
from datetime import timedelta

import discord

from .config import ROLES, role_label
from .db import parse_iso, split_roles
from . import retries
from .services import key_clock, joined, checkpoint_label, find_channel, server_setting
from .votes import expected_end, slot_end

log = logging.getLogger("raidbot")

# What the organizer picks when swapping someone out. The code is what gets analyzed later.
REASONS = {"no_show": "Did not show up", "cant_make_it": "Can't make it", "wrong_role": "Role did not fit",
           "prog_mismatch": "Prog did not fit", "other": "Other (write the reason)"}


def minutes_played(party, now):
    """Minutes between the real start ("We started", else the slot's start) and `now`, never more than the slot's
    length."""
    scheduled = party["actual_minutes"] or party["minutes"]
    started = party["started_utc"] if "started_utc" in party.keys() and party["started_utc"] else party["start_utc"]
    elapsed = (now - parse_iso(started)).total_seconds() / 60
    return max(0, min(scheduled, round(elapsed)))


def name_of(db, discord_id):
    player = db.get_player(discord_id)
    return player["display_name"] if player else str(discord_id)


def character_text(char):
    """'Name @ World', or 'no character' when the player did not pick one."""
    return "no character" if char is None else f"{char['name']} @ {char['world']}"


def character_json(char):
    return None if char is None else {"name": char["name"], "world": char["world"],
                                      "lodestone_id": char["lodestone_id"], "fflogs_id": char["fflogs_id"]}


def reason_label(code, text):
    label = REASONS.get(code, code or "")
    return f"{label}: {text}" if text and code == "other" else (f"{label}. {text}" if text else label)


# ---------------------------------------------------------------- validation of a swap

def swap_warnings(ctx, party, in_id, in_role, moving=False):
    """Plain-language problems with putting `in_id` into `party` as `in_role`. Empty means nothing to warn about.

    Warnings never block: an organizer can force the swap.
    """
    return [text for _, text in swap_checks(ctx, party, in_id, in_role, moving)]


def swap_checks(ctx, party, in_id, in_role, moving=False):
    """swap_warnings as [(short tag, sentence)]: the tag fits a dropdown line ('below target', 'day max')."""
    return swap_checks_many(ctx, party, [in_id], in_role, moving)[str(in_id)]


def swap_checks_many(ctx, party, ids, in_role, moving=False):
    """{discord_id: swap_checks(...)} for many players with a handful of queries (pickers list dozens)."""
    db, cfg = ctx.db, ctx.cfg
    run_id, slot_key = party["run_id"], party["slot_key"]
    ids = [str(d) for d in ids]
    players = db.players_by_ids(ids, db.run(run_id)["fight_id"])
    ticked = db.ticked_keys_many(run_id, ids)
    mine_of = {} if moving else db.player_parties_many(run_id, ids)
    limits = {} if moving else db.limits_many(run_id, ids, cfg)
    cps = None
    result = {}
    for in_id in ids:
        out = []
        player = players.get(in_id)
        roles = split_roles(player["roles"]) if player else []
        if not roles:
            out.append(("not signed up", "They have not signed up (no roles set with /availability)."))
        elif in_role not in roles:
            out.append(("not their role", f"They do not list {role_label(in_role)} among their roles "
                                           f"({', '.join(role_label(r) for r in roles)})."))
        prog = player["prog_index"] if player else None
        if prog is not None and party["target_idx"] is not None and prog < party["target_idx"]:
            cps = cps if cps is not None else db.checkpoints(db.run(run_id)["fight_id"])
            out.append(("below target", f"Their prog ({checkpoint_label(cps, prog)}) is below the party's target "
                                        f"({checkpoint_label(cps, party['target_idx'])})."))
        if slot_key not in ticked.get(in_id, set()):
            out.append(("didn't tick", "They did not tick this slot."))
        if not moving:                                      # already seated in this slot: limits do not change
            mine = mine_of.get(in_id, [])
            for p in mine:
                if p["slot_key"] == slot_key:
                    out.append(("in this slot", f"They are already in party {p['party_index'] + 1} of this same slot."))
            lim = limits[in_id]
            today = sum(p["slot_key"][:10] == slot_key[:10] for p in mine)
            if today >= lim["max_per_day"]:
                out.append(("day max", f"This would be party {today + 1} for them today (their max is "
                                       f"{lim['max_per_day']})."))
            if len(mine) >= lim["max_per_run"]:
                out.append(("run max", f"This would be party {len(mine) + 1} of the run for them (their max is "
                                       f"{lim['max_per_run']})."))
        result[in_id] = out
    return result


def comp_text(counts):
    """'1 Main tank, 1 Off tank, ...' for a {role: count} dict."""
    return ", ".join(f"{counts.get(r, 0)} {role_label(r)}" for r in ROLES)


def comp_warnings(ctx, party, changes):
    """Warn when the party's role mix would stop matching the configured composition.

    `changes` is {discord_id: new_role} applied to the current members (a swap is the new id with the old removed)."""
    members = {m["discord_id"]: m["role"] for m in ctx.db.party_members(party["id"])}
    for did, role in changes.items():
        if role is None:
            members.pop(did, None)
        else:
            members[did] = role
    want = ctx.cfg["party"]
    have = {r: sum(v == r for v in members.values()) for r in ROLES}
    if all(have[r] == want.get(r, 0) for r in ROLES):
        return []
    return ["The roles would be " + ", ".join(f"{have[r]} {role_label(r)}" for r in ROLES)
            + " instead of " + ", ".join(f"{want.get(r, 0)} {role_label(r)}" for r in ROLES) + "."]


# ---------------------------------------------------------------- Discord side effects

async def thread_of(ctx, party):
    """The party's thread (its own, else its slot's for parties posted before), or None."""
    thread_id = ctx.db.party_thread_id(party)
    if not thread_id or ctx.get_channel is None:
        return None
    try:
        return await ctx.get_channel(int(thread_id))
    except Exception:
        log.exception("could not open thread %s", thread_id)
        return None


async def refresh_party_message(ctx, party_id):
    """Rewrite the party's announcement from the database (members, ended line). Returns an error text or ''."""
    from .posting import NO_PING, party_message
    from .party_views import PartyActionsView
    party = ctx.db.party(party_id)
    if party is None or not party["message_id"]:
        return ""
    thread = await thread_of(ctx, party)
    if thread is None:
        return "I could not find the party's thread to update its message."
    run = ctx.db.run(party["run_id"])
    try:
        await thread.get_partial_message(int(party["message_id"])).edit(
            content=party_message(run, party, party, ctx.db.party_members(party_id), ctx.db.checkpoints(run["fight_id"]),
                                  ctx.db.party_member_characters(party_id)),
            allowed_mentions=NO_PING,
            view=PartyActionsView.of(party, ctx.now(), pf=bool(ctx.db.party_pf(party_id))))
    except Exception as e:
        log.exception("could not edit the message of party %s", party_id)
        text = f"I could not update the party message ({e})."
        if await retries.add_if_forbidden(
                ctx, e, "party_message", party_id, guild_id=run["guild_id"], channel_id=retries.channel_of(thread),
                payload={"party_id": party_id},
                what=f"update the message of party {party['party_index'] + 1} ({party['slot_key'][:10]} "
                     f"{key_clock(party['slot_key'])}) in **{run['name']}** (I need View Channel and Read Message History)"):
            text += " I'll update it by myself once I have the permission."
        return text
    return ""


@retries.runner("party_message")
async def _retry_party_message(ctx, payload):
    party = ctx.db.party(payload["party_id"])
    if party is None or await thread_of(ctx, party) is None:
        return None                                     # disbanded, or its thread was deleted
    err = await refresh_party_message(ctx, payload["party_id"])
    return None if err else True                        # refused again: counted by add(); anything else: give up


async def post_party_rating_prompt(ctx, party_id):
    """Put this party's own "Rate" button into its thread (used when it ends before the slot does)."""
    from .views import RatePromptView
    party = ctx.db.party(party_id)
    thread = await thread_of(ctx, party) if party else None
    if thread is None or not ctx.db.claim_party_rating(party_id, ctx.now()):   # the minute loop got there first
        return False
    try:
        from .posting import RATE_PROMPT
        await thread.send(RATE_PROMPT.format(what="party"), view=RatePromptView([party]))
    except Exception:
        log.exception("could not post the rating prompt of party %s", party_id)
        ctx.db.release_party_rating(party_id)             # the minute loop tries again
        return False
    return True


async def auto_end_parties(ctx):
    """Minute loop: every confirmed party whose time has run out becomes done, ended at its automatic end (its
    "We started" time plus the slot's length, else the slot's end). The thread is told it can still record when the
    party really finished."""
    ended = []
    for row in ctx.db.parties_to_auto_end():
        end = expected_end(row)
        if end <= ctx.now() and ctx.db.end_party(row["id"], end, "auto", row["actual_minutes"] or row["minutes"],
                                                 scheduled_end=slot_end(row)):
            ended.append((row["id"], row["guild_id"]))
    from . import prog_queue
    from .party_views import finish_open
    for party_id, guild_id in ended:                # each step on its own: the party is already done, nothing retries
        here = joined(ctx, guild_id)
        steps = [lambda: prog_queue.enqueue_party_end(ctx, party_id)]
        if here:                                    # the bot is in that server: update the party's message too
            steps.append(lambda: refresh_party_message(ctx, party_id))
        for step in steps:
            try:
                result = step()
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                log.exception("after auto-ending party %s", party_id)
        party = ctx.db.party(party_id)              # None: its event was deleted meanwhile
        if here and party is not None and finish_open(party, ctx.now()):     # not when the bot was down past the hour
            await say_in_thread(ctx, party_id, TIME_UP)
    return [party_id for party_id, _ in ended]


TIME_UP = ("⏰ Time's up, so I marked the party as ended. Still playing? Press **🏁 Ended now** when you stop "
           "(within the hour) so your play time and logs match.")


async def say_in_thread(ctx, party_id, text, mentions=None):
    """Post a line in the party's thread. Best effort: a missing thread or permission is logged, never raised."""
    party = ctx.db.party(party_id)
    thread = await thread_of(ctx, party) if party else None
    if thread is None:
        return False
    try:
        await thread.send(text, allowed_mentions=mentions or discord.AllowedMentions.none())
        return True
    except Exception:
        log.warning("could not post in the thread of party %s", party_id, exc_info=True)
        return False


async def apply_swap(ctx, guild_id, party_id, out_id, in_id, in_role, actor_id, *, reason_code, reason_text,
                     warnings=None, in_name=None, source="panel"):
    """Do a swap and tell everyone (a one-operation edit, see party_edit.py). Returns (change_id, problems), problems
    being Discord steps that failed. Raises ValueError when the swap no longer applies to the party."""
    from . import party_edit
    party = ctx.db.party(party_id)
    op = {"op": "swap", "party": party_id, "out": str(out_id), "in": str(in_id), "role": in_role,
          "reason": {"code": reason_code, "text": reason_text}, "source": source}
    result, ids, problems = await party_edit.apply(ctx, guild_id, party["slot_id"], [op], actor_id, warnings=warnings,
                                                   names={str(in_id): in_name} if in_name else None)
    if result.errors or not ids:
        raise ValueError("swap does not apply to this party")
    return ids[0], problems


# ---------------------------------------------------------------- JSON round trip

def party_json(ctx, party_id):
    """The party as editable JSON, same member shape as the solver's draft, plus the solver's original."""
    db = ctx.db
    party = db.party(party_id)
    run = db.run(party["run_id"])
    cps = db.checkpoints(run["fight_id"])
    chars = db.party_member_characters(party_id)
    member = lambda m: {"player": m["discord_id"], "name": name_of(db, m["discord_id"]),   # noqa: E731
                        "character": character_json(chars.get(m["discord_id"])),
                        "role": m["role"], "helper": bool(m["is_helper"]), "placed_down": bool(m["placed_down"]),
                        "distance": m["distance"]}
    original = db.party_original(party_id)
    return {
        "version": 1, "party_id": party_id, "run": run["name"], "slot": party["slot_key"],
        "party": party["party_index"],
        "target": {"index": party["target_idx"], "name": checkpoint_label(cps, party["target_idx"])},
        "members": [member(m) for m in db.party_members(party_id)],
        "reasons": {},
        "force": False,
        "_help": "Edit members, then /party import. Every removed player needs an entry in reasons, like "
                 '{"123": {"code": "no_show", "text": ""}} (codes: ' + ", ".join(REASONS) + "). Set force to true "
                 "to accept validation warnings. Do not change party_id.",
        "original": None if original is None else {
            "target_index": original["target_idx"],
            "members": [{"player": m["discord_id"], "role": m["role"], "helper": bool(m["is_helper"]),
                         "placed_down": bool(m["placed_down"]), "distance": m["distance"]}
                        for m in original["members"]]},
    }


def plan_import(ctx, data, guild_id):
    """Turn an edited party JSON into (party_id, ops, warnings, errors).

    ops: {"kind": "swap", out, in, role, code, text} or {"kind": "role", player, role}. Removed and added players
    are paired in file order, so their numbers must match. Warnings are the same validation a swap in the panel gets.
    """
    errors, warnings, ops = [], [], []
    try:
        party_id = int(data["party_id"])
        new = [(str(m["player"]), m["role"]) for m in data["members"]]
    except (KeyError, TypeError, ValueError):
        return None, [], [], ["The file is not a party export (needs party_id and members with player and role)."]
    party = ctx.db.party(party_id)
    run = ctx.db.run(party["run_id"]) if party is not None else None
    if run is None or str(run["guild_id"]) != str(guild_id):        # party ids count up: never another server's
        return party_id, [], [], ["That is not a party of this server."]
    if party["status"] not in ("confirmed", "done"):
        return party_id, [], [], ["That party is not approved, so it cannot be edited."]
    if any(role not in ROLES for _, role in new) or len({p for p, _ in new}) != len(new):
        return party_id, [], [], ["Every member needs a unique player and a role of main_tank, off_tank, regen, shield, melee, ranged or caster."]
    old = {m["discord_id"]: m["role"] for m in ctx.db.party_members(party_id)}
    removed = [p for p in old if p not in dict(new)]
    added = [(p, r) for p, r in new if p not in old]
    if len(removed) != len(added):
        return party_id, [], [], [f"{len(removed)} player(s) removed but {len(added)} added: the party size must stay the same."]
    reasons = data.get("reasons") or {}
    for out_id, (in_id, role) in zip(removed, added):
        r = reasons.get(out_id) or {}
        code, text = r.get("code"), str(r.get("text") or "")[:300]
        if code not in REASONS or (code == "other" and not text):
            errors.append(f"{name_of(ctx.db, out_id)} ({out_id}) was removed: add reasons[\"{out_id}\"] with a code "
                          f"({', '.join(REASONS)}) and, for other, a text.")
        ops.append({"kind": "swap", "out": out_id, "in": in_id, "role": role, "code": code, "text": text})
        warnings += [f"{name_of(ctx.db, in_id)}: {w}" for w in swap_warnings(ctx, party, in_id, role)]
    for did, role in new:
        if did in old and old[did] != role:
            ops.append({"kind": "role", "player": did, "role": role})
    changes = {o["out"]: None for o in ops if o["kind"] == "swap"}
    changes.update({o["in"]: o["role"] for o in ops if o["kind"] == "swap"})
    changes.update({o["player"]: o["role"] for o in ops if o["kind"] == "role"})
    warnings += comp_warnings(ctx, party, changes)
    return party_id, ops, warnings, errors


def dumps(data):
    return json.dumps(data, indent=2, ensure_ascii=False).encode()
