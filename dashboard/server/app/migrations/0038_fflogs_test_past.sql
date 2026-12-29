-- /fflogs test of a party that was already played: the report code its tester gave for the fight and the times. The
-- search never uses it; the result says whether the search found it. NULL = a test started before playing.
ALTER TABLE fflogs_tests ADD COLUMN given_code TEXT;
