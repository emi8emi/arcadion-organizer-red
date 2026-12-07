-- Per-user timezones: the player's own (players.tz, NULL = never set), else the server's (/settings set timezone),
-- else New York. players.timezone stays unused: its New York default can't tell "chose New York" from "never set".
ALTER TABLE players ADD COLUMN tz TEXT;
ALTER TABLE guild_settings ADD COLUMN timezone TEXT;
