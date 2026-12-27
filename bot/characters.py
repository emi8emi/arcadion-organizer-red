"""Characters: verified-only links between a Discord player and FFXIV characters (alts allowed).

A player starts a *claim* (name + world + one-time code), puts the code in their Lodestone Character
Profile, and /character verify checks it. Only verified characters exist in `characters`; the Lodestone
id is the identity, so a rename or transfer never breaks the link. One pending claim per player.
FFLogs ids are looked up after verification and used to keep name/world current (see `refresh`).
No Discord imports, so services.py and the signup code can use it.
The tables themselves belong to the dashboard's migrations (dashboard/server/app/migrations/).
"""
import re
import secrets
from datetime import datetime, timedelta, timezone

from .db import parse_iso

NAME_RE = re.compile(r"^[A-Za-z'-]{2,15} [A-Za-z'-]{2,15}$")
WORLD_RE = re.compile(r"^[A-Za-z]{3,20}$")
TOKEN_TTL = timedelta(hours=1)
VERIFY_COOLDOWN = timedelta(seconds=30)      # between Lodestone lookups per player
MAX_CHARACTERS = 8

def parse_character(name, world):
    """Tidy what a player typed. Raises ValueError with a player-friendly message."""
    name = " ".join((name or "").split())
    world = (world or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("A character name is a first and last name, like Y'shtola Rhul.")
    if not WORLD_RE.match(world):
        raise ValueError("The world is a single word, like Exodus.")
    return " ".join(w[:1].upper() + w[1:].lower() for w in name.split()), world.capitalize()


def new_token():
    return "raidbot-" + secrets.token_hex(3)


def label(char):
    return f"{char['name']} @ {char['world']}"


# ------------------------------------------------------------------ characters

def list_characters(db, discord_id):
    return db.characters_of(discord_id)


def get_character(db, discord_id, char_id):
    """A character by row id, only if it belongs to this player (else None)."""
    return db.character(char_id, discord_id)


def owns(db, discord_id, name, world):
    return db.character_named(name, world, discord_id) is not None


def delete_character(db, discord_id, char_id, now=None):
    """Unlink a character. Its FFLogs progress stays cached (by Lodestone id) but no longer counts for the player."""
    row = get_character(db, discord_id, char_id)
    deleted = db.delete_character(char_id, discord_id)
    if deleted and row is not None:
        db.mark_unlinked_if_orphaned(row["lodestone_id"], now or datetime.now(timezone.utc))
    return deleted


def characters_line(db, discord_id):
    chars = list_characters(db, discord_id)
    if not chars:
        return "Characters: none (use /character add)"
    return "Characters: " + ", ".join(label(c) for c in chars)


# ------------------------------------------------------------------ claims (one pending per player)

def get_claim(db, discord_id):
    return db.claim(discord_id)


def start_claim(db, discord_id, name, world, now):
    """Begin (or replace) the player's single pending claim. Returns the new code."""
    token = new_token()
    db.start_claim(discord_id, name, world, token, now)
    return token


def renew_claim(db, discord_id, now):
    token = new_token()
    db.renew_claim(discord_id, token, now)
    return token


def claim_fresh(claim, now):
    return now - parse_iso(claim["token_utc"]) <= TOKEN_TTL


def cooldown_left(claim, now):
    """Seconds until the next Lodestone lookup is allowed (0 if now)."""
    if not claim["last_try_utc"]:
        return 0
    left = parse_iso(claim["last_try_utc"]) + VERIFY_COOLDOWN - now
    return max(0, int(left.total_seconds()) + 1) if left.total_seconds() > 0 else 0


def touch_claim(db, discord_id, now):
    db.touch_claim(discord_id, now)


def complete_claim(db, discord_id, profile, now):
    """The code was found: store the character and end the claim. Returns (character row, displaced owner id).

    If another player held this Lodestone character, their link is removed (taking over is allowed because
    only someone who controls the profile can get here). Their signups keep pointing at nothing (FK SET NULL).
    """
    return db.complete_claim(discord_id, profile.lodestone_id, profile.name, profile.world, now)


# ------------------------------------------------------------------ FFLogs sync

async def refresh(db, fflogs, char, now):
    """Bring a character's name/world/FFLogs id up to date from FFLogs. Returns (row, changed).

    Call this before validating a player's progress. It never raises: with no FFLogs client, an FFLogs
    outage, or a character FFLogs does not know yet, the stored row is returned unchanged.
    """
    if fflogs is None:
        return char, False
    from .fflogs import FFLogsError
    try:
        ident = None
        if char["fflogs_id"]:
            ident = await fflogs.identity(fflogs_id=char["fflogs_id"])
        if ident is None or ident.lodestone_id != char["lodestone_id"]:
            ident = await fflogs.identity(lodestone_id=char["lodestone_id"])
    except FFLogsError:
        return char, False
    if ident is None or ident.lodestone_id != char["lodestone_id"]:
        return char, False
    changed = (ident.name, ident.world) != (char["name"], char["world"])
    return db.sync_character(char["id"], ident.name, ident.world, ident.fflogs_id, now), changed


def party_clash(db, member_ids, pf, name, world, lodestone_id):
    """Why `name@world` (Lodestone id) can't be a Party Finder player of a party, or None. It can't be any linked
    character of a member (`member_ids`), nor a PF player already there: `pf` is [(where, name, world, lodestone
    id)], `where` the text after "already in this party" ("" or " (PF ranged)")."""
    same = lambda n, w, lid: ((lid and lodestone_id and str(lid) == str(lodestone_id))          # noqa: E731
                              or ((n or "").lower(), (w or "").lower()) == (name.lower(), world.lower()))
    who = f"{name}@{world}"
    for did in member_ids:
        if any(same(c["name"], c["world"], c["lodestone_id"]) for c in db.characters_of(did)):
            return f"{who} is <@{did}>'s character, and they're already in this party."
    for where, n, w, lid in pf:
        if same(n, w, lid):
            return f"{who} is already in this party{where}."
    return None
