-- The real start and end of a party (its thread's "We started" / "We actually finished" buttons), so the automatic
-- end, the ratings and the FFLogs lookup follow when the party really played; and a lyrics source per server for the
-- opening announcement.
ALTER TABLE parties ADD COLUMN started_utc TEXT;          -- "We started": the automatic end is this + the slot's length
ALTER TABLE parties ADD COLUMN finished_utc TEXT;         -- "We actually finished", after an automatic end (once)
ALTER TABLE parties ADD COLUMN scheduled_end_utc TEXT;    -- the slot's end when the party ended: its natural end
ALTER TABLE guild_settings ADD COLUMN lyrics_source TEXT; -- a Spotify/YouTube playlist URL or an artist name (luneby)
