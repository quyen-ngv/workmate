-- What a connection holds, written by people (services/connections.py): the AI reads it to pick which connection to
-- search or read (source_connections, the "Connected sources" part of its prompt).
ALTER TABLE connections ADD COLUMN description TEXT NOT NULL DEFAULT '';
