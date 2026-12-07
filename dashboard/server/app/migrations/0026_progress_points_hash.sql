-- Which prog points a character's FFLogs map row was scored with (progpoints.fingerprint). A full read made with
-- different points replaces checkpoint_idx instead of keeping the max, so a reach inflated by older points can drop.
ALTER TABLE character_progress ADD COLUMN points_hash TEXT;
