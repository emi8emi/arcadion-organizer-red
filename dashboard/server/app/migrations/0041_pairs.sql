-- Two players the organizers want in one party, per event, set before the solver runs (/run hub -> Pairs). The export
-- sends them to the solver as `pairs`, which tries hard but never drops a party for one. Additive.
CREATE TABLE player_pairs (
    id        INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id    INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    a_id      TEXT NOT NULL,
    b_id      TEXT NOT NULL,
    days      TEXT NOT NULL DEFAULT '',                  -- '2026-11-02,2026-11-03'; empty = every day both signed up for
    made_by   TEXT,
    made_utc  TEXT NOT NULL,
    CHECK (a_id <> b_id),
    UNIQUE (run_id, a_id, b_id)
);
