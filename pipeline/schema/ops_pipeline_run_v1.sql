-- One row per stage per pipeline/run_platform_day.py run.
-- Status: ok (ran, evidence present), degraded (ran with a gap: a skipped source, stale or
-- empty output), failed (non-zero exit or timeout), skipped (not run: not wired yet, not a
-- trading day, or excluded with --only). gaps lists every reason in plain words.
CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE IF NOT EXISTS ops.pipeline_run (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    as_of DATE NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'degraded', 'failed', 'skipped')),
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL,
    exit_code INTEGER,
    row_count BIGINT,
    latest_data_date DATE,
    gaps JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    git_commit TEXT,
    host TEXT,
    UNIQUE (run_id, stage)
);

CREATE INDEX IF NOT EXISTS pipeline_run_as_of_stage_idx ON ops.pipeline_run (as_of, stage);
