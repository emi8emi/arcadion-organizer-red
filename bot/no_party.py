"""Why a player has no party, in words. The solver says why as data (`unmatched_players[].why`), stored per day in
`draft_no_party`; its own plain text can mention dislikes, which are confidential, so players never see that one."""
from .config import ROLES

CODES = ("signups", "roles", "prog", "seats", "other")
_MANY = {"main_tank": "main tanks", "off_tank": "off tanks", "regen": "regen healers", "shield": "shield healers",
         "melee": "melee", "ranged": "ranged", "caster": "casters"}
_SEAT = {"main_tank": "main tank", "off_tank": "off tank", "regen": "regen healer", "shield": "shield healer",
         "melee": "melee", "ranged": "ranged", "caster": "caster"}


def clean(why):
    """(code, roles) from a draft file's `why`; anything unknown (an older solver, a bad file) is 'other'."""
    why = why if isinstance(why, dict) else {}
    code = why.get("code") if why.get("code") in CODES else "other"
    given = why.get("roles") if isinstance(why.get("roles"), list) else []
    roles = [r for r in ROLES if r in given] if code in ("roles", "seats") else []
    return ("other", []) if code == "roles" and not roles else (code, roles)


def _named(roles, names, tanks, healers):
    roles, out = set(roles), []
    for pair, word in (({"main_tank", "off_tank"}, tanks), ({"regen", "shield"}, healers)):
        if pair <= roles:
            out.append(word)
            roles -= pair
        else:
            out += [names[r] for r in ROLES if r in pair & roles]
    return out + [names[r] for r in ROLES if r in roles - {"main_tank", "off_tank", "regen", "shield"}]


def needs_text(roles):
    """'a shield healer', '2 melee', 'a main tank and a caster': the open seats of a party."""
    roles = list(roles)
    each = [(r, roles.count(r)) for r in ROLES if r in roles]
    named = [f"{n} {_MANY[r]}" if n > 1 else f"{'an' if _SEAT[r][0] in 'aeiou' else 'a'} {_SEAT[r]}" for r, n in each]
    return " and ".join([", ".join(named[:-1]), named[-1]] if len(named) > 1 else named)


def open_roles(party, taken):
    """The roles of a party plan ({role: seats}) that the roles in `taken` leave open."""
    taken = list(taken)
    return [r for r in ROLES for _ in range(max(0, party.get(r, 0) - taken.count(r)))]


def player_text(row, party_size):
    """The line in the player's own /myschedule."""
    roles = [r for r in row["roles"].split(",") if r]
    if row["code"] == "signups":
        why = f"fewer than {party_size} players signed up for your slots. More slots = better odds!"
    elif row["code"] == "roles":
        why = f"not enough {' or '.join(_named(roles, _MANY, 'tanks', 'healers'))} at your times."
    elif row["code"] == "prog":
        why = "the others at your times were at a different prog point."
    elif row["code"] == "seats":
        names = _named(roles, _SEAT, "tank", "healer")
        taken = f"all the {names[0]} seats were taken" if len(names) == 1 else "all the seats for your roles were taken"
        why = f"{taken}. You'll get priority next time."
    else:
        why = "we couldn't fit you in at your times."
    return f"No party this time: {why}"


def short_text(row):
    """The same reason in a few words, for the organizers' list."""
    roles = [r for r in row["roles"].split(",") if r]
    if row["code"] == "signups":
        return "too few signups"
    if row["code"] == "roles":
        return f"not enough {' or '.join(_named(roles, _MANY, 'tanks', 'healers'))}"
    if row["code"] == "prog":
        return "different prog point"
    if row["code"] == "seats":
        return f"{'/'.join(_named(roles, _SEAT, 'tank', 'healer')) or 'their'} seats taken"
    return "didn't fit at their times"


def organizer_lines(db, run_id, day, limit=10):
    """'• Iris: not enough healers' for everyone the day's draft left out."""
    rows = db.no_party_rows(run_id, day)
    lines = [f"• {r['display_name'] or r['discord_id']}: {short_text(r)}" for r in rows[:limit]]
    return lines + ([f"… and {len(rows) - limit} more"] if len(rows) > limit else [])


def schedule_line(db, run, row, uid, party_size):
    """The player's reason for one day (`row` of run_days), once the day's parties are settled: nothing while the
    draft still waits for approval, or when the day was cancelled."""
    drafts, approved = db.day_party_counts(run["id"], row["day"])
    if row["cancelled_utc"] or drafts or not (approved or row["exported_utc"]):
        return None
    mine = db.no_party_row(run["id"], row["day"], uid)
    return player_text(mine, party_size) if mine else None
