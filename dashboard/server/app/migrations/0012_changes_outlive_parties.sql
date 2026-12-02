-- Deleting a party (organizers can now delete any party) must not erase the change log: a player who was taken out of
-- it still reads the reason from the notice. party_changes keeps its run and slot; party_id becomes NULL.
ALTER TABLE party_changes ALTER COLUMN party_id DROP NOT NULL;
ALTER TABLE party_changes DROP CONSTRAINT party_changes_party_id_fkey;
ALTER TABLE party_changes ADD CONSTRAINT party_changes_party_id_fkey
    FOREIGN KEY (party_id) REFERENCES parties(id) ON DELETE SET NULL;
