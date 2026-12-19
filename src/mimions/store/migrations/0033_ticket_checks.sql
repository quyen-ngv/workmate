-- per-ticket choices for the office's test checks (test_scope, tests_catch_change, flaky_rerun); NULL = the office settings
ALTER TABLE tickets ADD COLUMN checks_json TEXT;
