-- The bot runs the solver itself. One bot-wide setting (the solver uses the host's computer, so it is not per server).
-- No row = the defaults.
CREATE TABLE solver_settings (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    mode          TEXT NOT NULL DEFAULT 'request' CHECK (mode IN ('auto', 'request', 'manual')),
    wait_minutes  INTEGER NOT NULL DEFAULT 60 CHECK (wait_minutes > 0)
);

-- One closed day the solver is asked about or has run for. `due_utc` NULL while waiting = only when the host presses
-- Run now. manual = the host or a failure left the day to the organizers.
CREATE TABLE solver_requests (
    run_id       INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    day          TEXT NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('waiting', 'running', 'done', 'manual')),
    due_utc      TEXT,
    created_utc  TEXT NOT NULL,
    PRIMARY KEY (run_id, day)
);

-- Why a player has no party on a day, from the day's draft: a code the bot words for the player (see bot/no_party.py).
CREATE TABLE draft_no_party (
    run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    day         TEXT NOT NULL,
    discord_id  TEXT NOT NULL,
    code        TEXT NOT NULL,
    roles       TEXT NOT NULL DEFAULT '',           -- comma-separated: the roles that lacked players, or the player's own
    PRIMARY KEY (run_id, day, discord_id)
);
