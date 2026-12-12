-- The event's name is in a day's export, and so in its fingerprint: renaming the event between export and import made
-- the draft look stale. The name a day was first exported under is kept and used for that day from then on.
ALTER TABLE run_days ADD COLUMN export_name TEXT;
