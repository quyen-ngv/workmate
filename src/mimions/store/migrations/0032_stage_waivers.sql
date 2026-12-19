-- Checks people waived in a stage run (services/stages.py waive): [{check, by, by_name, reason, at, via}].
-- They hold for that run only: a new attempt, another stage or a reopen starts with none.
ALTER TABLE stage_runs ADD COLUMN waivers_json TEXT NOT NULL DEFAULT '[]';
