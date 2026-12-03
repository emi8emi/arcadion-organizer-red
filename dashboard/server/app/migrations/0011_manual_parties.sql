-- Parties built by hand: an organizer creates an empty approved party in any slot (no solver draft needed) and fills it
-- with the slot editor. party_changes.kind gains 'create'. Additive; existing rows keep working.
ALTER TABLE party_changes DROP CONSTRAINT party_changes_kind_check;
ALTER TABLE party_changes ADD CONSTRAINT party_changes_kind_check CHECK (
    kind IN ('swap', 'role', 'ended', 'end_override', 'end_undo', 'move', 'remove', 'add', 'pf_add', 'pf_remove', 'create'));
