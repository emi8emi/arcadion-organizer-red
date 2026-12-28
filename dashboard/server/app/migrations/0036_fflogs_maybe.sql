-- A log the party-end FFLogs search found with some of the party in it, but too few to call it theirs: the tester or
-- an organizer is asked (✅ / ❌) before anything is read from it. One per party, the latest.
CREATE TABLE party_fflogs_maybe (
    party_id     INTEGER PRIMARY KEY REFERENCES parties(id) ON DELETE CASCADE,
    code         TEXT NOT NULL,
    players      TEXT NOT NULL,                       -- JSON [[name, world], ...]: who is in its pulls during the party
    answer       TEXT CHECK (answer IN ('yes', 'no')),
    answered_by  TEXT,
    answered_utc TEXT
);
