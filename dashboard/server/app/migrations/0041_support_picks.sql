-- Who a helper would like to support (play with), one player per fight and server. A wish for the solver
-- (players[].supports), chosen by the helper in /availability. Additive.
CREATE TABLE support_picks (
    fight_id    INTEGER NOT NULL REFERENCES fights(id),
    guild_id    TEXT NOT NULL,
    helper_id   TEXT NOT NULL,
    player_id   TEXT NOT NULL,
    picked_utc  TEXT NOT NULL,
    PRIMARY KEY (fight_id, guild_id, helper_id)
);

-- Organizers ignore one helper's picks. Kept apart from the pick, so picking someone else does not undo it.
CREATE TABLE support_picks_ignored (
    fight_id     INTEGER NOT NULL REFERENCES fights(id),
    guild_id     TEXT NOT NULL,
    helper_id    TEXT NOT NULL,
    ignored_by   TEXT,
    ignored_utc  TEXT NOT NULL,
    PRIMARY KEY (fight_id, guild_id, helper_id)
);

-- Organizers switched support picks off for a whole fight in their server.
CREATE TABLE support_picks_off (
    fight_id  INTEGER NOT NULL REFERENCES fights(id),
    guild_id  TEXT NOT NULL,
    off_by    TEXT,
    off_utc   TEXT NOT NULL,
    PRIMARY KEY (fight_id, guild_id)
);

-- The pick is frozen at the day's cutoff with the rest of the signup (ignoring and switching off are not).
ALTER TABLE day_snapshots ADD COLUMN supports TEXT;
