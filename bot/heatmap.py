"""Live signup heatmap for organizers: ticks per slot, split by role, plus a "could it fill?" hint."""
from collections import defaultdict
from datetime import date

from .config import ROLES, ROLE_SHORT
from .db import parse_iso, split_roles
from .services import et_offset, key_clock, status_label

MESSAGE_LIMIT = 1900     # Discord allows 2000 characters per message


def match_players(role_sets, party):
    """Greedy-free bipartite matching of players to party seats (Kuhn's algorithm).

    Returns the set of player indices that got a seat. A full party fits when its size
    equals the number of seats.
    """
    seats = [r for r in ROLES for _ in range(party[r])]
    owner = {}                                            # seat index -> player index

    def try_player(i, seen):
        for s, role in enumerate(seats):
            if role in role_sets[i] and s not in seen:
                seen.add(s)
                if s not in owner or try_player(owner[s], seen):
                    owner[s] = i
                    return True
        return False

    for i in range(len(role_sets)):
        try_player(i, set())
    return set(owner.values())


def estimate_parties(role_sets, party):
    """How many full parties the role mix alone could support (ignores prog and player limits)."""
    seats = sum(party.values())
    remaining = list(range(len(role_sets)))
    count = 0
    while len(remaining) >= seats:
        matched = match_players([role_sets[i] for i in remaining], party)
        if len(matched) < seats:
            break
        remaining = [p for k, p in enumerate(remaining) if k not in matched]
        count += 1
    return count


def slot_table(db, run, cfg):
    """One dict per slot that has at least one tick, in time order."""
    by_slot = defaultdict(list)
    for r in db.tick_rows(run["id"]):
        by_slot[r["slot_key"]].append(r)
    table = []
    for s in db.run_slots(run["id"]):
        rows = by_slot.get(s["slot_key"])
        if not rows:
            continue
        role_sets = [set(split_roles(r["roles"])) for r in rows]
        table.append({
            "key": s["slot_key"],
            "roles": {r: sum(r in rs for rs in role_sets) for r in ROLES},
            "total": len(rows),
            "parties": estimate_parties(role_sets, cfg["party"]),
        })
    return table


def day_summary(db, run, cfg, day):
    """For one day: (players who finished roles and prog, players who still need to, slots that could fill)."""
    ticks = [r for r in db.tick_rows(run["id"]) if r["slot_key"][:10] == day]
    ready = {r["discord_id"] for r in ticks if split_roles(r["roles"]) and r["prog_index"] is not None}
    incomplete = {r["discord_id"] for r in ticks} - ready
    fillable = sum(1 for row in slot_table(db, run, cfg) if row["key"][:10] == day and row["parties"] > 0)
    return len(ready), len(incomplete), fillable


def pack(head, blocks):
    """Join the headline and the blocks into messages under the Discord length limit."""
    messages, cur = [], "\n".join(head)
    for b in blocks:
        if len(cur) + len(b) + 1 > MESSAGE_LIMIT:
            messages.append(cur)
            cur = b
        else:
            cur += "\n" + b
    messages.append(cur)
    return messages


def _clock(key):
    """A slot key's ET time for a table column, 8 wide: ' 5:00 PM'."""
    return f"{key_clock(key)[:-3]:>8}"


def _offset(db, run, day, tz):
    """' · your time is ET +5h' for a day's title (at its first slot), or '' for a New York reader or none given."""
    if not tz:
        return ""
    first = next((s for s in db.run_slots(run["id"]) if s["slot_key"][:10] == day), None)
    text = et_offset(parse_iso(first["start_utc"]), tz) if first else None
    return f" · {text}" if text else ""


def render_availability(db, run, cfg, day=None, preface=None, tz=None):
    """Heatmap of an availability-only event (like when2meet): how many people ticked each slot and how many
    groups of `party_size` that makes. With `day`, the names of who is free are listed under that day's table."""
    size = run["party_size"] or 8
    ticks = db.tick_rows(run["id"])
    who = defaultdict(list)
    for r in ticks:
        who[r["slot_key"]].append(r["display_name"])
    signed = {r["discord_id"] for r in ticks}
    head = [f"**{run['name']}** ({status_label(run['status'])}): {len(signed)} people have ticked slots. "
            f"Looking for groups of {size}."]
    if preface:
        head = head[:1] + list(preface) + head[1:]
    head.append(f"Times are ET (New York). \"groups\" = how many full groups of {size} the ticks could make.")
    days = defaultdict(list)
    for slot in db.run_slots(run["id"]):
        days[slot["slot_key"][:10]].append(slot["slot_key"])
    blocks = []
    for d in sorted(days):
        if day and d != day:
            continue
        lines = ["    time  people  groups"]
        for key in days[d]:
            n = len(who.get(key, []))
            lines.append(f"{_clock(key)}  {n:>6}  {'✓ ' + str(n // size) if n >= size else '--'}")
        block = f"**{date.fromisoformat(d).strftime('%a %d %b')}**{_offset(db, run, d, tz)}\n```\n" + "\n".join(lines) + "\n```"
        if day:
            names = []
            for key in days[d]:
                got = sorted(who.get(key, []), key=str.lower)
                if got:
                    shown = ", ".join(got[:15]) + (f" and {len(got) - 15} more" if len(got) > 15 else "")
                    names.append(f"{key_clock(key)}: {shown}")
            block += "\n" + ("\n".join(names) if names else "Nobody has ticked a slot on that day.")
        blocks.append(block)
    if not blocks:
        blocks.append("No one has ticked any slots yet." if not day else "No slots on that day.")
    return pack(head, blocks)


def render(db, run, cfg, day=None, preface=None, tz=None):
    """The heatmap as a list of messages, each under the Discord length limit.

    `preface` (a list of lines, e.g. each day's cutoff and state) goes under the headline. Times are ET; with `tz`
    (the reader's own) each day says how their clock differs.
    """
    if run["mode"] == "availability":
        return render_availability(db, run, cfg, day, preface, tz)
    table = slot_table(db, run, cfg)
    ticks = db.tick_rows(run["id"])
    signed = {r["discord_id"] for r in ticks}
    incomplete = {r["discord_id"] for r in ticks if not split_roles(r["roles"]) or r["prog_index"] is None}

    head = [f"**{run['name']}** ({status_label(run['status'])}): {len(signed)} players have ticked slots"
            + (f", {len(incomplete)} still need roles or prog" if incomplete else "") + ".",
            f"Times are ET (New York). MT/OT = main/off tank, RG/SH = regen/shield healer, ML/RN/CS = melee/ranged/caster: ticked players who can play that role (flex players count in each). "
            "\"fill\" = full parties the role mix could support, ignoring prog and limits; `--` = cannot fill."]
    if preface:
        head = head[:1] + list(preface) + head[1:]
    days = defaultdict(list)
    for row in table:
        days[row["key"][:10]].append(row)
    if day:
        days = {d: v for d, v in days.items() if d == day}

    blocks = []
    for d in sorted(days):
        title = date.fromisoformat(d).strftime("%a %d %b")
        lines = ["    time  " + " ".join(f"{ROLE_SHORT[r]:>2}" for r in ROLES) + "  all  fill"]
        for row in days[d]:
            mark = f"✓ ~{row['parties']}" if row["parties"] else "--"
            counts = " ".join(f"{row['roles'][r]:>2}" for r in ROLES)
            lines.append(f"{_clock(row['key'])}  {counts}  {row['total']:>3}  {mark}")
        blocks.append(f"**{title}**{_offset(db, run, d, tz)}\n```\n" + "\n".join(lines) + "\n```")
    if not blocks:
        blocks.append("No one has ticked any slots yet." if not day else "No ticks on that day.")

    return pack(head, blocks)
