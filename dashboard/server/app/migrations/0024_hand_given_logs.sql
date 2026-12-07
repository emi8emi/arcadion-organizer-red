-- A log link an organizer adds by hand is checked against FFLogs: the linked characters in it are read from that
-- report only (prog_jobs.report_code), and the party's result is recomputed (party_fflogs.manual_check).
ALTER TABLE prog_jobs ADD COLUMN report_code TEXT;
ALTER TABLE party_fflogs ADD COLUMN manual_check TEXT CHECK (manual_check IN ('checking', 'ok', 'unconfirmed'));
