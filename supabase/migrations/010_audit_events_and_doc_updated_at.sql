-- ============================================================
-- 010_audit_events_and_doc_updated_at.sql
-- 1. documents.updated_at : track document edits/reprocesses so
--                           stale-document (90-day) checks work.
-- 2. audit_events         : security & document lifecycle log
--                           (401 auth rejections, 403 access denied,
--                           uploads, updates, reprocesses, deletes).
-- ============================================================

-- ── 1. documents.updated_at + trigger ───────────────────────
ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT now();

UPDATE documents
    SET updated_at = created_at
    WHERE updated_at IS NULL;

DROP TRIGGER IF EXISTS update_documents_modtime ON documents;
CREATE TRIGGER update_documents_modtime
    BEFORE UPDATE ON documents
    FOR EACH ROW EXECUTE PROCEDURE update_modified_column();

-- ── 2. audit_events ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS audit_events (
    id            UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    event_type    TEXT NOT NULL CHECK (event_type IN (
                      'auth_rejected',
                      'access_denied',
                      'document_upload',
                      'document_update',
                      'document_reprocess',
                      'document_delete'
                  )),
    actor_id      UUID,                   -- no FK: demo users are not in auth.users
    actor_role    TEXT,
    actor_label   TEXT,                   -- display_name or email, for admin audit view only
    resource_type TEXT,                   -- 'auth' | 'endpoint' | 'document'
    resource_id   TEXT,
    resource_name TEXT,
    reason        TEXT,                   -- short safe code/label; never raw tokens or secrets
    created_at    TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_events_created_at
    ON audit_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_event_type
    ON audit_events(event_type);

ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Admins can read audit_events"
    ON audit_events FOR SELECT
    TO authenticated
    USING (
        EXISTS (
            SELECT 1 FROM profiles
            WHERE profiles.id = auth.uid()
              AND profiles.role = 'admin'
        )
    );
