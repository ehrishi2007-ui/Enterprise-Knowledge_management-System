-- ============================================================
-- 011_reports.sql
-- Stores generated weekly admin digest reports (metrics snapshot,
-- executive summary, HTML content, output paths, delivery status).
-- ============================================================

CREATE TABLE IF NOT EXISTS reports (
    id                UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    week_key          TEXT NOT NULL,
    period_start      TIMESTAMPTZ NOT NULL,
    period_end        TIMESTAMPTZ NOT NULL,
    period_label      TEXT,
    metrics_json      JSONB NOT NULL DEFAULT '{}',
    executive_summary TEXT,
    recommendations   JSONB DEFAULT '[]',
    summary_source    TEXT DEFAULT 'fallback' CHECK (summary_source IN ('gemini', 'fallback')),
    html_path         TEXT,
    pdf_path          TEXT,
    html_content      TEXT,
    email_status      TEXT DEFAULT 'skipped' CHECK (email_status IN ('sent', 'skipped', 'failed')),
    email_recipients  TEXT[] DEFAULT '{}',
    webhook_status    TEXT DEFAULT 'skipped' CHECK (webhook_status IN ('sent', 'skipped', 'failed')),
    created_at        TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_reports_week_key
    ON reports(week_key);
CREATE INDEX IF NOT EXISTS idx_reports_created_at
    ON reports(created_at DESC);

ALTER TABLE reports ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Admins can read reports"
    ON reports FOR SELECT
    TO authenticated
    USING (
        EXISTS (
            SELECT 1 FROM profiles
            WHERE profiles.id = auth.uid()
              AND profiles.role = 'admin'
        )
    );
