-- What is needed to check later how well trust predicts a party, and to replace it with something better
-- (bot/trust_records.py). Nothing reads these yet. Additive.

-- Every pull of a mapped fight the FFLogs lookups download anyway, per character whose reports were read. Two people who
-- upload the same pull make two reports: compare started_utc.
CREATE TABLE fflogs_pulls (
    lodestone_id   TEXT NOT NULL,
    report_code    TEXT NOT NULL,
    pull_id        INTEGER NOT NULL,             -- the pull's number in the report
    fight_id       INTEGER NOT NULL REFERENCES fights(id) ON DELETE CASCADE,
    encounter_id   INTEGER,
    started_utc    TEXT,
    duration_s     INTEGER,
    phase_abs      INTEGER,                      -- FFLogs' phase number, intermissions counted
    boss_pct       REAL,                         -- FFLogs' fightPercentage: what was left
    kill           INTEGER NOT NULL DEFAULT 0,
    present        INTEGER,                      -- was the character in this pull (NULL: the report's players were not read)
    checkpoint_idx INTEGER,                      -- furthest checkpoint, for pulls that were scored in full
    points_hash    TEXT,                         -- the prog points file checkpoint_idx was scored with
    recorded_utc   TEXT NOT NULL,
    PRIMARY KEY (lodestone_id, report_code, pull_id)
);
CREATE INDEX fflogs_pulls_fight ON fflogs_pulls (fight_id, lodestone_id, started_utc);

-- What trust said about every member when their party started. How far it got is in party_fflogs.
CREATE TABLE party_forecasts (
    party_id     INTEGER NOT NULL REFERENCES parties(id) ON DELETE CASCADE,
    discord_id   TEXT NOT NULL,
    role         TEXT NOT NULL,
    is_helper    INTEGER NOT NULL DEFAULT 0,
    target_idx   INTEGER,
    prog_idx     INTEGER,                        -- what they signed up with
    logs_idx     INTEGER,                        -- furthest checkpoint FFLogs confirmed
    ready_idx    INTEGER,                        -- where trust seats them, and the furthest it allows
    max_idx      INTEGER,
    trust        REAL,
    trust_level  TEXT,
    trust_events INTEGER,
    kills        INTEGER,
    last_played_utc TEXT,
    rules        TEXT NOT NULL,                  -- trust.RULES: which version of the trust rules this is
    recorded_utc TEXT NOT NULL,
    PRIMARY KEY (party_id, discord_id)
);
