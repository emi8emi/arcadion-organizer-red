-- Who held the fight's helper role when a day was exported (a JSON list of Discord ids). Import uses this list, so
-- a bot that has just restarted and can't see role members yet does not make that day's draft look stale.
ALTER TABLE run_days ADD COLUMN export_role_helpers TEXT;
