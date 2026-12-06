-- The FFLogs prog map: how far each character got on every fight that has a prog point file.
-- Keyed by Lodestone id, not characters.id, so a character's progress survives being unlinked: a player's reach
-- is read only through their current characters, and unlinked rows are purged after prog_cache_days.
CREATE TABLE character_progress (
    lodestone_id      TEXT NOT NULL,
    fight_id          INTEGER NOT NULL REFERENCES fights(id) ON DELETE CASCADE,
    kills             INTEGER NOT NULL DEFAULT 0,    -- lifetime kills FFLogs ranked, every expansion's version
    cleared           INTEGER NOT NULL DEFAULT 0,
    best_report       TEXT,                          -- the furthest pull (or newest kill): report code
    best_fight_id     INTEGER,                       --   and fight id in it
    best_encounter    INTEGER,
    best_phase        INTEGER,                       -- FFLogs lastPhase
    best_phase_abs    INTEGER,                       -- FFLogs lastPhaseAsAbsoluteIndex (intermissions counted)
    best_intermission INTEGER,
    best_boss_pct     DOUBLE PRECISION,              -- FFLogs fightPercentage
    best_at_utc       TEXT,
    checkpoint_idx    INTEGER,                       -- highest checkpoint of the fight's prog point file
    checked_utc       TEXT NOT NULL,
    PRIMARY KEY (lodestone_id, fight_id)
);

CREATE TABLE character_scans (
    lodestone_id        TEXT PRIMARY KEY,
    fflogs_id           INTEGER,
    scanned_utc         TEXT NOT NULL,
    newest_report_start DOUBLE PRECISION,            -- epoch ms of the newest report read; refreshes stop there
    unlinked_utc        TEXT                         -- set when no player has the character any more
);

ALTER TABLE prog_jobs DROP CONSTRAINT prog_jobs_reason_check;
ALTER TABLE prog_jobs ADD CONSTRAINT prog_jobs_reason_check CHECK (reason IN ('register', 'party_end', 'refresh'));
