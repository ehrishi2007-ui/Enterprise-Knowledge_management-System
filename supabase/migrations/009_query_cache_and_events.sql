-- ============================================================
-- 009_query_cache_and_events.sql
-- 1. query_cache  : role/department-scoped answer cache with TTL
--                   and document-based invalidation.
-- 2. query_events : one row per /api/chat/ask request (cache hit/miss,
--                   latency, errors, role/department snapshot) used by
--                   the weekly digest. Written by the backend only.
-- ============================================================

-- ── 1. Answer cache ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS query_cache (
    cache_key            TEXT PRIMARY KEY,            -- sha256(version | access scope | normalized question)
    normalized_question  TEXT        NOT NULL,
    scope                TEXT        NOT NULL,        -- e.g. "role=student|dept=engineering|filter=all"
    answer               TEXT        NOT NULL,
    citations            JSONB       DEFAULT '[]',
    source_document_ids  TEXT[]      DEFAULT '{}',    -- documents cited by the answer (for invalidation)
    hit_count            INT         DEFAULT 0,
    created_at           TIMESTAMPTZ DEFAULT now(),
    expires_at           TIMESTAMPTZ NOT NULL,
    last_hit_at          TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_query_cache_expires_at
    ON query_cache(expires_at);
CREATE INDEX IF NOT EXISTS idx_query_cache_source_docs
    ON query_cache USING GIN (source_document_ids);

ALTER TABLE query_cache ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Admins can read query_cache"
    ON query_cache FOR SELECT
    TO authenticated
    USING (EXISTS (SELECT 1 FROM profiles WHERE profiles.id = auth.uid() AND profiles.role = 'admin'));

-- ── 2. Per-request query events ─────────────────────────────
CREATE TABLE IF NOT EXISTS query_events (
    id                 UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    message_id         UUID REFERENCES chat_messages(id) ON DELETE SET NULL,
    user_id            UUID,                 -- no FK: demo users are not in auth.users
    user_role          TEXT,                 -- snapshot at query time
    user_department    TEXT,                 -- snapshot at query time
    department_filter  TEXT,
    question           TEXT,                 -- admin-only; used for knowledge-gap analysis
    cache_hit          BOOLEAN DEFAULT false,
    latency_ms         INT     DEFAULT 0,
    had_error          BOOLEAN DEFAULT false,
    error_type         TEXT,                 -- coarse category, never raw error text
    source_count       INT     DEFAULT 0,
    low_confidence     BOOLEAN DEFAULT false,
    created_at         TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_query_events_created_at
    ON query_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_query_events_message_id
    ON query_events(message_id);

ALTER TABLE query_events ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Admins can read query_events"
    ON query_events FOR SELECT
    TO authenticated
    USING (EXISTS (SELECT 1 FROM profiles WHERE profiles.id = auth.uid() AND profiles.role = 'admin'));
