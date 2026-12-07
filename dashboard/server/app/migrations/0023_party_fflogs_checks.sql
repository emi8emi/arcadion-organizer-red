-- What FFLogs found for a party goes to the organizers' channel once per result (notified_utc), where an organizer
-- confirms or rejects it (verdict) or, when nothing was found, adds a log link by hand (manual_link).
ALTER TABLE party_fflogs ADD COLUMN notified_utc TEXT;
ALTER TABLE party_fflogs ADD COLUMN verdict TEXT CHECK (verdict IN ('correct', 'wrong'));
ALTER TABLE party_fflogs ADD COLUMN verdict_by TEXT;
ALTER TABLE party_fflogs ADD COLUMN verdict_utc TEXT;
ALTER TABLE party_fflogs ADD COLUMN manual_link TEXT;
ALTER TABLE party_fflogs ADD COLUMN manual_by TEXT;
ALTER TABLE party_fflogs ADD COLUMN manual_utc TEXT;
-- Results stored before this migration were never posted; don't post them all at once now.
UPDATE party_fflogs SET notified_utc = checked_utc;
