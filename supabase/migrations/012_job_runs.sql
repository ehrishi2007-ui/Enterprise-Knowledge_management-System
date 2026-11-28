-- ============================================================
-- 012_job_runs.sql
-- Tracks scheduled and manual execution of background digest
-- and alert jobs for observability and idempotency.
-- ============================================================

CREATE TABLE IF NOT EXISTS job_runs (
    id           UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    job_name     TEXT NOT NULL,
    run_key      TEXT NOT NULL,
    trigger_type TEXT DEFAULT 'scheduled' CHECK (trigger_type IN ('scheduled', 'manual')),
    status       TEXT NOT NULL CHECK (status IN ('running', 'completed', 'skipped', 'failed')),
    report_id    UUID REFERENCES reports(id) ON DELETE SET NULL,
    details      JSONB DEFAULT '{}',
    error        TEXT,
    started_at   TIMESTAMPTZ DEFAULT now(),
    finished_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_job_runs_job_key_status
    ON job_runs(job_name, run_key, status);
CREATE INDEX IF NOT EXISTS idx_job_runs_started_at
    ON job_runs(started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_runs_completed_key
    ON job_runs(job_name, run_key)
    WHERE status = 'completed';

ALTER TABLE job_runs ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Admins can read job_runs"
    ON job_runs FOR SELECT
    TO authenticated
    USING (
        EXISTS (
            SELECT 1 FROM profiles
            WHERE profiles.id = auth.uid()
              AND profiles.role = 'admin'
        )
    );
