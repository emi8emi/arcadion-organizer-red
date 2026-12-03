-- A party can ask for help from its thread: who asked, when and why. Cleared when the help arrived.
ALTER TABLE parties ADD COLUMN help_requested_utc TEXT;
ALTER TABLE parties ADD COLUMN help_by TEXT;
ALTER TABLE parties ADD COLUMN help_note TEXT;
