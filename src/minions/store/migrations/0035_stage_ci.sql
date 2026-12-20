-- CI of the pull request's head commit, kept on the stage pr run (services/prwatch.py, domain/ci.py, AO-26):
-- {commit, status, failed, red_commit, rounds: [{commit, at}], waiting, people}. A new stage pr run starts from {}.
ALTER TABLE stage_runs ADD COLUMN ci_json TEXT NOT NULL DEFAULT '{}';
