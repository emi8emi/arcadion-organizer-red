-- Availability events (mode 'availability') are bare: no signup cutoff, each slot stays open until it starts.
-- A day's stored cutoff becomes its last slot start, so "is this day still open" works as before.
UPDATE run_days d SET cutoff_utc = last.start_utc, planned_cutoff_utc = last.start_utc
FROM (SELECT s.run_id, substr(s.slot_key, 1, 10) AS day, max(s.start_utc) AS start_utc
      FROM slots s JOIN runs r ON r.id = s.run_id WHERE r.mode = 'availability'
      GROUP BY s.run_id, substr(s.slot_key, 1, 10)) last
WHERE d.run_id = last.run_id AND d.day = last.day;

-- The live grid card an organizer posted in a channel (bot/grid_card.py): where it is and what it last showed.
ALTER TABLE runs ADD COLUMN grid_channel_id TEXT;
ALTER TABLE runs ADD COLUMN grid_message_id TEXT;
ALTER TABLE runs ADD COLUMN grid_hash TEXT;
