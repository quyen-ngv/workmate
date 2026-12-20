-- Claude session transcripts mirrored by the SDK's session store (runtimes/session_store.py), so a chat or a stage
-- resumes after a restart, on another host or in another folder. Keyed by the session id alone: ids are UUIDs, and a
-- session moved to another working directory is still the same conversation.
CREATE TABLE session_entries (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  subpath TEXT NOT NULL DEFAULT '',   -- '' = the main transcript; subagents/agent-<id> otherwise
  uuid TEXT,                          -- the entry's idempotency key, when it has one
  entry_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX session_entries_by_session ON session_entries(session_id, subpath, seq);
CREATE UNIQUE INDEX session_entries_uuid ON session_entries(session_id, subpath, uuid) WHERE uuid IS NOT NULL;
