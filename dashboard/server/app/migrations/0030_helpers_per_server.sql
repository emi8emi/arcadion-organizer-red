-- Helper grants and support needs belong to one server: they are part of that server's solver input (and its
-- fingerprint), so a grant in one server must not change another server's drafts. New tables keep the change
-- additive; helper_grants and support_needs are kept but no longer read.
CREATE TABLE server_helper_grants (
    fight_id     INTEGER NOT NULL REFERENCES fights(id),
    guild_id     TEXT NOT NULL,
    discord_id   TEXT NOT NULL,
    granted_by   TEXT,
    granted_utc  TEXT NOT NULL,
    PRIMARY KEY (fight_id, guild_id, discord_id)
);

CREATE TABLE server_support_needs (
    fight_id    INTEGER NOT NULL REFERENCES fights(id),
    guild_id    TEXT NOT NULL,
    discord_id  TEXT NOT NULL,
    helpers     INTEGER NOT NULL CHECK (helpers BETWEEN 1 AND 7),
    required    BOOLEAN NOT NULL DEFAULT FALSE,
    set_by      TEXT,
    set_utc     TEXT NOT NULL,
    PRIMARY KEY (fight_id, guild_id, discord_id)
);

-- Which server a grant was made in was never stored: each one is kept in every server that has an event of that
-- fight (what those servers already saw), and their organizers can revoke what isn't theirs.
INSERT INTO server_helper_grants (fight_id, guild_id, discord_id, granted_by, granted_utc)
SELECT DISTINCT g.fight_id, r.guild_id, g.discord_id, g.granted_by, g.granted_utc
FROM helper_grants g JOIN runs r ON r.fight_id = g.fight_id;

INSERT INTO server_support_needs (fight_id, guild_id, discord_id, helpers, required, set_by, set_utc)
SELECT DISTINCT n.fight_id, r.guild_id, n.discord_id, n.helpers, n.required, n.set_by, n.set_utc
FROM support_needs n JOIN runs r ON r.fight_id = n.fight_id;
