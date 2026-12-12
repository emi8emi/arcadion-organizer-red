-- A player's selected prog is per fight: players.prog_index was one number for "the current fight", so with
-- events of two fights open at once a checkpoint picked in one showed up (or crashed the export) in the other.
-- players.prog_index is kept (additive) but no longer read.
CREATE TABLE player_prog (
    discord_id   TEXT NOT NULL REFERENCES players(discord_id) ON DELETE CASCADE,
    fight_id     INTEGER NOT NULL REFERENCES fights(id) ON DELETE CASCADE,
    prog_index   INTEGER NOT NULL,
    updated_utc  TEXT,
    PRIMARY KEY (discord_id, fight_id)
);

-- The old number belongs to the fight of the newest event the player ticked, when it is a checkpoint of that fight;
-- for any other fight the player picks their prog again.
INSERT INTO player_prog (discord_id, fight_id, prog_index, updated_utc)
SELECT DISTINCT ON (p.discord_id) p.discord_id, r.fight_id, p.prog_index, p.updated_utc
FROM players p
JOIN availability a ON a.discord_id = p.discord_id
JOIN runs r ON r.id = a.run_id
WHERE p.prog_index IS NOT NULL
  AND EXISTS (SELECT 1 FROM checkpoints c WHERE c.fight_id = r.fight_id AND c.idx = p.prog_index)
ORDER BY p.discord_id, r.id DESC;
