-- One thread per approved party (parties posted before keep their slot's thread), and the cleanup that deletes a
-- party's thread some days after the party ended (per server: thread_cleanup_days; 0 = never).
ALTER TABLE parties ADD COLUMN thread_id TEXT;                -- the party's own Discord thread
ALTER TABLE parties ADD COLUMN thread_deleted_utc TEXT;       -- when cleanup deleted it (or found it gone)
ALTER TABLE slots ADD COLUMN thread_deleted_utc TEXT;         -- same, for the old shared slot threads
ALTER TABLE guild_settings ADD COLUMN thread_cleanup_days INTEGER;   -- NULL = the bot's default

-- The Confirm / Can't make it message in a party's own thread (slot threads keep confirm_prompts 'thread').
CREATE TABLE party_confirm_prompts (
    party_id     INTEGER PRIMARY KEY REFERENCES parties(id) ON DELETE CASCADE,
    channel_id   TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    posted_utc   TEXT NOT NULL,
    reminded_utc TEXT                              -- when the "starts soon" reminder went out
);
