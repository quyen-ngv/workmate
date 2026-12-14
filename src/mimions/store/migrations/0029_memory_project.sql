-- A memory learned in a project's ticket or chat belongs to that project (services/memory.py): prompts load the
-- project's memories and the general ones (project_id NULL), never another project's.
ALTER TABLE memories ADD COLUMN project_id TEXT;
CREATE INDEX idx_memories_project ON memories(project_id, deleted_at);
