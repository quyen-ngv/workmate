-- Each stretch of time a ticket waited and why (services/waits.py, AO-47): reason is one of queue, overlap, blocker,
-- capacity, budget, paused, restart; cause_key the ticket it waited for, if any. Waits for a person are read from
-- interactions, not written here. ended_at NULL = still waiting.
CREATE TABLE ticket_waits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    cause_key TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX idx_ticket_waits_open ON ticket_waits(ticket_id, ended_at);
CREATE INDEX idx_ticket_waits_started ON ticket_waits(started_at);
