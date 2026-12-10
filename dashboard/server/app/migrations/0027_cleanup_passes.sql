-- How often a character got past each prog point tagged `cleanup`: one row per pull that got past it (so re-reading a
-- report never counts twice). character_progress.passes_hash is the prog point fingerprint a full read counted them
-- with; NULL = never counted (trust then seats as before).
CREATE TABLE cleanup_passes (
    lodestone_id TEXT NOT NULL,
    fight_id INTEGER NOT NULL,
    checkpoint_idx INTEGER NOT NULL,
    report_code TEXT NOT NULL,
    fight_no INTEGER NOT NULL,
    PRIMARY KEY (lodestone_id, fight_id, checkpoint_idx, report_code, fight_no)
);
ALTER TABLE character_progress ADD COLUMN passes_hash TEXT;
