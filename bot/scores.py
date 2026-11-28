"""Per-player scores sent to the solver as players[].scores (each 0..1, 0.5 = neutral).

They are passive measures: they are left out of the export's fingerprint (`solver_io.fingerprint`), so a change here
never makes a draft stale.

* reliability: provisional. (parties played + 1) / (parties played + no-shows + 2), the mean of a Beta(1, 1) prior,
  so a player with no history is 0.5, many parties played and no no-shows rises towards 1 and a no-show with little
  history falls below the solver's `low_reliability` line (0.4). A no-show is a swap or removal with the reason
  "Did not show up" in `party_changes`. Late declines and "can't make it" are not counted yet.
* consistency: neutral until the FFLogs prog scorer feeds it.
* skill: neutral until a measurement exists.
"""
NEUTRAL = 0.5


def neutral():
    return {"reliability": NEUTRAL, "consistency": NEUTRAL, "skill": NEUTRAL}


def reliability(played, no_shows):
    return round((played + 1) / (played + no_shows + 2), 3)


def for_players(db, ids):
    """{discord_id: {"reliability", "consistency", "skill"}} for every id in `ids`."""
    ids = [str(i) for i in ids]
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    played = {r["discord_id"]: r["n"] for r in db.conn.execute(
        f"SELECT discord_id, COUNT(*) AS n FROM play_log WHERE discord_id IN ({marks}) GROUP BY discord_id", ids)}
    missed = {r["player_id"]: r["n"] for r in db.conn.execute(
        f"SELECT player_id, COUNT(*) AS n FROM party_changes WHERE reason_code = 'no_show' "
        f"AND kind IN ('swap', 'remove') AND player_id IN ({marks}) GROUP BY player_id", ids)}
    out = {}
    for did in ids:
        out[did] = {**neutral(), "reliability": reliability(played.get(did, 0), missed.get(did, 0))}
    return out
