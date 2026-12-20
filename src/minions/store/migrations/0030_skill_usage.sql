-- How an AI-written skill is used (services/skills.py): reads, edits, last use, pin and archive. Kept in the database
-- so that reading a skill never writes into the skills git folder. The row key is the skill's address.
-- An archived skill's row moves to scope 'archived' with the archive folder's name as `name` (it may carry a date
-- suffix) and the skill's own name in `orig_name`, so a new skill may take the old name while the archive waits.
CREATE TABLE skill_usage (
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    view_count INTEGER NOT NULL DEFAULT 0,
    patch_count INTEGER NOT NULL DEFAULT 0,
    last_viewed_at TEXT,
    last_patched_at TEXT,
    created_at TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT,
    orig_name TEXT,
    PRIMARY KEY (scope, owner, name)
);
