-- The party-end FFLogs search is one search per party: it lists the reports of the member FFLogs found most often
-- (then the next, then alts) and scores everyone from the report with the party's pulls. fflogs_find_stats counts,
-- per character (by Lodestone id, so it survives relinking), how often such a lookup found them. prog_jobs.errors
-- counts FFLogs failures apart from the "not uploaded yet" waits in attempts, so a job stops after a few.
CREATE TABLE fflogs_find_stats (
    lodestone_id  TEXT PRIMARY KEY,
    tried         INTEGER NOT NULL DEFAULT 0,
    found         INTEGER NOT NULL DEFAULT 0,
    last_utc      TEXT
);
ALTER TABLE prog_jobs ADD COLUMN errors INTEGER NOT NULL DEFAULT 0;
