-- FFLogs party check: how sure a result is, which members the log showed, Party Finder characters, test parties.

-- A hidden event per server that holds the parties of /fflogs test (left out of every list and of scores).
ALTER TABLE runs ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0;

-- A Party Finder seat can name the character who sat in it (checked on the Lodestone), so the FFLogs check can
-- find the log through them and count them as expected players. `name` stays the organizer's free-text label.
ALTER TABLE party_pf ADD COLUMN char_name TEXT;
ALTER TABLE party_pf ADD COLUMN char_world TEXT;
ALTER TABLE party_pf ADD COLUMN lodestone_id TEXT;
ALTER TABLE party_pf ADD COLUMN char_by TEXT;
ALTER TABLE party_pf ADD COLUMN char_utc TEXT;
ALTER TABLE party_pf ADD COLUMN in_log INTEGER;          -- set by the FFLogs check: was this character in the party's log

-- How many of the party's expected players the log had, how sure that makes the result, and which report it is.
ALTER TABLE party_fflogs ADD COLUMN confidence TEXT CHECK (confidence IN ('sure', 'unsure'));
ALTER TABLE party_fflogs ADD COLUMN expected_found INTEGER;
ALTER TABLE party_fflogs ADD COLUMN report_code TEXT;

-- Per member: was any of their characters in the party's log (no row: checked before this existed).
CREATE TABLE party_fflogs_members (
    party_id   INTEGER NOT NULL REFERENCES parties(id) ON DELETE CASCADE,
    discord_id TEXT NOT NULL,
    in_log     INTEGER NOT NULL,
    PRIMARY KEY (party_id, discord_id)
);

-- A party made by /fflogs test: who ran it, where to post the result, what they meant to try.
CREATE TABLE fflogs_tests (
    party_id    INTEGER PRIMARY KEY REFERENCES parties(id) ON DELETE CASCADE,
    guild_id    TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    tester_id   TEXT NOT NULL,
    scenario    TEXT,
    created_utc TEXT NOT NULL,
    ended_utc   TEXT
);
CREATE INDEX idx_fflogs_tests_tester ON fflogs_tests(tester_id) WHERE ended_utc IS NULL;

-- The reports the FFLogs check accepted as the party's (enough expected players, or given by hand): only their
-- pulls make the party's result.
CREATE TABLE party_fflogs_reports (
    party_id INTEGER NOT NULL REFERENCES parties(id) ON DELETE CASCADE,
    code     TEXT NOT NULL,
    PRIMARY KEY (party_id, code)
);
