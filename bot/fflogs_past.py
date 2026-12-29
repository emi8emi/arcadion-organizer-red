"""/fflogs test of a party that was already played: a log link gives the fight and the times, nothing else. Who played
is still picked by hand and the search still has to find the log, or the test would only check what it was told."""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import characters as ch
from . import prog_map, prog_queue

log = logging.getLogger("raidbot")

MAX_AGE = timedelta(days=7)
BREAK_MS = 60 * 60 * 1000      # pulls further apart than this are two sessions
SAME_PARTY = 4                 # players a pull shares with the linked one to be the same party's


@dataclass
class Past:
    code: str
    fight_id: int
    start: datetime
    end: datetime


async def read_past(ctx, user_id, url):
    """The party `user_id` played in this log: (Past, None), or (None, what to tell them). One FFLogs call.

    A log can hold a whole evening: the party is the one of the link's pull (`fight=12`), else of the last pull of a
    fight the check can read, with the pulls around it that have the player and most of the same people."""
    from .fflogs_views import LINK
    from .prog_scorer import PLAYER_META_QUERY
    url = (url or "").strip()
    match = LINK.match(url)
    if not match:
        return None, "That doesn't look like a log link. It should look like https://www.fflogs.com/reports/AbC123."
    code = match.group(1)
    try:
        data = await asyncio.wait_for(ctx.fflogs.query(PLAYER_META_QUERY % " server", {"code": code}), 10)
        meta = data["reportData"]["report"]
    except Exception as e:
        log.info("could not open report %s: %s", code, e)
        meta = None
    if not meta:
        return None, "I couldn't open that log: it's private, deleted, or the link is wrong."
    targets = prog_map.load_targets(ctx)
    pulls = [(f, t) for f in meta.get("fights") or [] for t in targets if prog_map._matches(t, f)]
    wanted = re.search(r"[#?&]fight=(\d+)", url)
    if wanted:
        pull = next((p for p in pulls if p[0]["id"] == int(wanted.group(1))), None)
        if pull is None:
            return None, "The pull in that link isn't of a fight I can check. Link one that is, or the whole log."
    elif pulls:
        pull = pulls[-1]
    else:
        return None, "That log has no pulls of a fight I can check."
    anchor, target = pull
    names = {a["id"]: prog_queue._key(a["name"], a.get("server")) for a in meta["masterData"]["actors"]
             if a.get("type") == "Player"}
    mine = ch.list_characters(ctx.db, user_id)

    def played(f):
        here = {names[i] for i in f.get("friendlyPlayers") or [] if i in names}
        return any(prog_queue._has(here, c["name"], c["world"]) for c in mine)
    if not played(anchor):
        return None, "None of your linked characters are in that pull. Someone who played has to run the test."
    people = set(anchor.get("friendlyPlayers") or [])
    party = [f for f, t in pulls if t is target and played(f)
             and len(people & set(f.get("friendlyPlayers") or [])) >= SAME_PARTY]
    first = last = party.index(anchor)
    while first > 0 and party[first]["startTime"] - party[first - 1]["endTime"] <= BREAK_MS:
        first -= 1
    for i in range(last + 1, len(party)):
        if party[i]["startTime"] - party[i - 1]["endTime"] > BREAK_MS:
            break
        last = i

    def at(ms):
        return datetime.fromtimestamp(((meta.get("startTime") or 0) + ms) / 1000, timezone.utc)
    past = Past(code, target.fight_id, at(party[first]["startTime"]), at(party[last]["endTime"]))
    if ctx.now() - past.end > MAX_AGE:
        return None, f"That party played more than {MAX_AGE.days} days ago. Pick a more recent one."
    return past, None
