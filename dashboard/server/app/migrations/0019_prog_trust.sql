-- Prog trust: when each character last played a fight (newest pull or kill seen in FFLogs), for rust and momentum,
-- and organizer overrides of a player's trust band per fight. Trust itself is computed at export, not stored.
ALTER TABLE character_progress ADD COLUMN last_played_utc TEXT;   -- newest report with a pull of the fight
ALTER TABLE character_progress ADD COLUMN last_kill_utc TEXT;     -- newest ranked kill

CREATE TABLE trust_overrides (
    discord_id TEXT NOT NULL,
    fight_id   INTEGER NOT NULL REFERENCES fights(id) ON DELETE CASCADE,
    level      TEXT NOT NULL CHECK (level IN ('high', 'low')),
    set_by     TEXT NOT NULL,
    set_utc    TEXT NOT NULL,
    PRIMARY KEY (discord_id, fight_id)
);
