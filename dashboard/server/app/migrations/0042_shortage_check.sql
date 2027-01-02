-- When the bot looked who is missing for one more party, some hours before the day's signups close (bot/shortage.py).
-- Once per day; empty = not yet. Additive.
ALTER TABLE run_days ADD COLUMN shortage_utc TEXT;
