-- The office improving its own code (services/selfimprove.py): one row per self-improvement ticket, and the
-- restart it led to.
CREATE TABLE self_improve (
    ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    state TEXT NOT NULL,          -- open | merged | restarting | live | rolled_back | skipped | closed
    before_sha TEXT,              -- main before the merge (what a failed start rolls back to)
    after_sha TEXT,               -- the merge commit
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_self_improve_state ON self_improve(state);
