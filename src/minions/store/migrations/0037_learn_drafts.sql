-- AO-78: a memory proposed by the run after a ticket is a draft: in no prompt and no search until a person confirms it.
ALTER TABLE memories ADD COLUMN draft INTEGER NOT NULL DEFAULT 0;
