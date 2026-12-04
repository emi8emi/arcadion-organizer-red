-- Players can say how far the party got (a checkpoint index) when FFLogs cannot tell us, and the bot keeps track of
-- whether FFLogs is answering so organizers can be warned (and the stale data shown as stale).
ALTER TABLE party_wrapups ADD COLUMN reached_idx INTEGER;

CREATE TABLE service_status (
    name           TEXT PRIMARY KEY,
    ok_utc         TEXT,          -- last successful call
    fail_since_utc TEXT,          -- start of the current run of failures; NULL while it works
    last_fail_utc  TEXT,
    last_error     TEXT,
    alerted_utc    TEXT           -- when organizers were told about the current outage
);
