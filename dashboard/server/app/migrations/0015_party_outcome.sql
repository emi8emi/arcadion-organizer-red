-- "Did the party reach its target?" is answered next to "did anyone hold it back?", each on its own, so a wrap-up row
-- can hold either answer (nobody = NULL means that question was not answered). Later, FFLogs will record the real result.
ALTER TABLE party_wrapups ALTER COLUMN nobody DROP NOT NULL;
ALTER TABLE party_wrapups ADD COLUMN reached_target BOOLEAN;
