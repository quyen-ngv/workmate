-- Jobs an external check started and the office waits for, kept on the stage run (services/external_wait.py, AO-56):
-- {check id: {job, followed, commit, since, until, timeout_min, poll_s, asked_at, summary, result}}. Kept in the
-- database so a restart polls the same job with the same deadline. A new stage run starts from {}.
ALTER TABLE stage_runs ADD COLUMN waiting_json TEXT NOT NULL DEFAULT '{}';
