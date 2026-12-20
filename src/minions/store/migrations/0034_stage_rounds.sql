-- Rounds of a stage run whose stage_complete failed (services/stages.py complete, AO-23): [{n, failed, summary, limit, at}].
-- They count toward the round limit; a waiver, "Cho thêm vòng" on the round-limit card or a new stage run starts again at 0.
ALTER TABLE stage_runs ADD COLUMN rounds_json TEXT NOT NULL DEFAULT '[]';
