"""Tests for weekly digest metrics aggregation and audit logging (Stage 2)."""

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from app.services.digest_metrics_service import compute_weekly_digest_metrics

REF = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


def _ts(days_ago: float = 0, hour: Optional[int] = None) -> str:
    dt = REF - timedelta(days=days_ago)
    if hour is not None:
        dt = dt.replace(hour=hour, minute=0, second=0, microsecond=0)
    return dt.isoformat()


# ── 1. Empty DB safety ──────────────────────────────────────────────────────

def test_empty_db_returns_valid_structure_with_no_false_alerts(fake_db):
    m = compute_weekly_digest_metrics(fake_db, reference_time=REF)
    assert m["period"]["week_key"] == "2026-W46"
    assert m["adoption"]["total_queries"] == {"current": 0, "previous": 0, "delta": 0, "pct_change": 0.0}
    assert m["adoption"]["active_users"]["current"] == 0
    assert m["knowledge_gaps"] == {"unanswered_or_low_confidence": [], "thumbs_down_questions": []}
    assert m["quality"]["faithfulness"]["current"] is None
    assert m["quality"]["error_rate"]["current"] is None
    assert m["quality"]["threshold_flags"] == []
    assert m["efficiency"]["cache_hit_rate"]["current"] is None
    assert m["efficiency"]["estimated_minutes_saved"] == 0.0
    assert "MINUTES_SAVED_PER_QUERY" in m["efficiency"]["time_saved_assumption"]
    assert m["document_health"]["total_documents"] == 0
    assert m["security"]["access_denied_count"]["current"] == 0
    assert len(m["daily_trends"]) == 14
    assert sum(1 for d in m["daily_trends"] if d["period"] == "previous") == 7
    assert sum(1 for d in m["daily_trends"] if d["period"] == "current") == 7


# ── 2. Adoption & usage + privacy ───────────────────────────────────────────

def test_adoption_wow_busiest_times_and_role_department_totals(fake_db):
    # Current week: 3 queries by 2 users (2 Engineering students, 1 HR lecturer)
    # Previous week: 2 queries by 1 user
    fake_db.tables["query_events"] = [
        {
            "id": "e1", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Secret employee question 1", "cache_hit": False, "latency_ms": 1000,
            "had_error": False, "source_count": 2, "low_confidence": False,
            "created_at": _ts(days_ago=1, hour=10),
        },
        {
            "id": "e2", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Secret employee question 2", "cache_hit": True, "latency_ms": 20,
            "had_error": False, "source_count": 2, "low_confidence": False,
            "created_at": _ts(days_ago=1, hour=10),
        },
        {
            "id": "e3", "user_id": "u2", "user_role": "lecturer", "user_department": "HR",
            "question": "Lecturer question", "cache_hit": False, "latency_ms": 1200,
            "had_error": False, "source_count": 1, "low_confidence": False,
            "created_at": _ts(days_ago=2, hour=14),
        },
        {
            "id": "p1", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Last week q1", "cache_hit": False, "latency_ms": 900,
            "had_error": False, "source_count": 1, "low_confidence": False,
            "created_at": _ts(days_ago=9, hour=9),
        },
        {
            "id": "p2", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Last week q2", "cache_hit": False, "latency_ms": 1100,
            "had_error": False, "source_count": 1, "low_confidence": False,
            "created_at": _ts(days_ago=10, hour=9),
        },
    ]

    m = compute_weekly_digest_metrics(fake_db, reference_time=REF)
    adoption = m["adoption"]
    assert adoption["total_queries"] == {"current": 3, "previous": 2, "delta": 1, "pct_change": 50.0}
    assert adoption["active_users"] == {"current": 2, "previous": 1, "delta": 1, "pct_change": 100.0}
    assert adoption["usage_by_role"] == {"student": 2, "lecturer": 1}
    assert adoption["usage_by_department"] == {"Engineering": 2, "HR": 1}
    assert adoption["busiest_hours"][0]["hour_utc"] == 10
    assert adoption["busiest_hours"][0]["count"] == 2
    assert adoption["busiest_days"][0]["count"] == 2

    # Privacy: adoption must contain totals only, never user IDs or question strings
    adoption_str = str(adoption)
    assert "Secret employee question" not in adoption_str
    assert "u1" not in adoption_str
    assert "u2" not in adoption_str


# ── 3. Knowledge gaps (low confidence + thumbs down + dedup) ────────────────

def test_knowledge_gaps_dedup_and_thumbs_down_resolution(fake_db):
    fake_db.tables["query_events"] = [
        # msg-1 appears in both query_events and metrics_log -> must count once
        {
            "id": "qe1", "message_id": "msg-1", "user_id": "u1",
            "question": "  What is the   travel policy? ", "cache_hit": False,
            "latency_ms": 500, "had_error": False, "source_count": 0, "low_confidence": True,
            "created_at": _ts(days_ago=1),
        },
        {
            "id": "qe2", "message_id": "msg-2", "user_id": "u2",
            "question": "what is the travel policy?", "cache_hit": False,
            "latency_ms": 500, "had_error": False, "source_count": 0, "low_confidence": True,
            "created_at": _ts(days_ago=2),
        },
        # Error query must NOT be treated as a knowledge gap
        {
            "id": "qe3", "message_id": "msg-err", "user_id": "u1",
            "question": "Broken error query", "cache_hit": False,
            "latency_ms": 100, "had_error": True, "source_count": 0, "low_confidence": False,
            "created_at": _ts(days_ago=1),
        },
        # Thumbs-down resolved via query_events
        {
            "id": "qe4", "message_id": "msg-td-1", "user_id": "u3",
            "question": "How do I reset VPN?", "cache_hit": False,
            "latency_ms": 400, "had_error": False, "source_count": 2, "low_confidence": False,
            "created_at": _ts(days_ago=1),
        },
    ]
    fake_db.tables["metrics_log"] = [
        {
            "id": "m1", "message_id": "msg-1", "user_id": "u1",
            "question": "What is the travel policy?", "hit_at_k": False,
            "precision_at_k": 0.0, "had_error": False, "created_at": _ts(days_ago=1),
        },
        # Low-retrieval query only in metrics_log (different message_id)
        {
            "id": "m2", "message_id": "msg-low-p", "user_id": "u2",
            "question": "Where is lab safety manual?", "hit_at_k": True,
            "precision_at_k": 0.15, "had_error": False, "created_at": _ts(days_ago=3),
        },
    ]
    # Thumbs-down fallback via chat_messages when neither query_events nor metrics_log has it
    fake_db.tables["chat_messages"] = [
        {
            "id": "cm-user-1", "conversation_id": "conv-9", "role": "user",
            "content": "What are cafeteria hours?", "created_at": _ts(days_ago=2, hour=9),
        },
        {
            "id": "msg-td-2", "conversation_id": "conv-9", "role": "assistant",
            "content": "I am not sure.", "created_at": _ts(days_ago=2, hour=10),
        },
    ]
    fake_db.tables["feedback"] = [
        {
            "id": "fb1", "message_id": "msg-td-1", "user_id": "u3",
            "rating": "not_helpful", "comment": "Outdated link", "created_at": _ts(days_ago=1),
        },
        {
            "id": "fb2", "message_id": "msg-td-2", "user_id": "u4",
            "rating": "not_helpful", "comment": "Missing weekend hours", "created_at": _ts(days_ago=2),
        },
        {
            "id": "fb3", "message_id": "msg-1", "user_id": "u1",
            "rating": "helpful", "comment": "Good", "created_at": _ts(days_ago=1),
        },
    ]

    gaps = compute_weekly_digest_metrics(fake_db, reference_time=REF)["knowledge_gaps"]
    unanswered = gaps["unanswered_or_low_confidence"]
    assert len(unanswered) == 2
    assert unanswered[0]["count"] == 2  # msg-1 + msg-2 (msg-1 NOT double-counted)
    assert unanswered[0]["reason"] == "no_sources"
    assert unanswered[0]["suggested_action"]
    assert unanswered[1]["question"] == "Where is lab safety manual?"
    assert unanswered[1]["reason"] == "low_precision"

    td = gaps["thumbs_down_questions"]
    assert len(td) == 2
    questions_td = {item["question"]: item for item in td}
    assert questions_td["How do I reset VPN?"]["comments"] == ["Outdated link"]
    assert questions_td["What are cafeteria hours?"]["comments"] == ["Missing weekend hours"]
    assert "u3" not in str(gaps) and "u4" not in str(gaps)


# ── 4. Quality metrics & threshold flags ────────────────────────────────────

def test_quality_metrics_and_threshold_flags(fake_db):
    fake_db.tables["query_events"] = [
        # 2 error queries out of 4 -> 50% error rate (> 5% max)
        # 1 of 2 non-error queries has sources -> 50% citation rate (< 80% min)
        {"id": "e1", "had_error": True, "source_count": 0, "created_at": _ts(1)},
        {"id": "e2", "had_error": True, "source_count": 0, "created_at": _ts(1)},
        {"id": "e3", "had_error": False, "source_count": 2, "created_at": _ts(1)},
        {"id": "e4", "had_error": False, "source_count": 0, "created_at": _ts(1)},
        # Previous week: healthy
        {"id": "p1", "had_error": False, "source_count": 2, "created_at": _ts(9)},
    ]
    fake_db.tables["metrics_log"] = [
        {
            "id": "m1", "ragas_status": "done", "faithfulness": 0.55,
            "precision_at_k": 0.40, "recall_at_k": 0.80, "mrr": 1.0, "hit_at_k": True,
            "created_at": _ts(1),
        },
        {
            "id": "m2", "ragas_status": "failed", "faithfulness": 0.99,  # ignored in faithfulness avg
            "precision_at_k": 0.40, "recall_at_k": 0.60, "mrr": 0.5, "hit_at_k": True,
            "created_at": _ts(2),
        },
        {
            "id": "pm1", "ragas_status": "done", "faithfulness": 0.90,
            "precision_at_k": 0.80, "recall_at_k": 0.90, "mrr": 1.0, "hit_at_k": True,
            "created_at": _ts(9),
        },
    ]

    q = compute_weekly_digest_metrics(fake_db, reference_time=REF)["quality"]
    assert q["faithfulness"]["current"] == 0.55
    assert q["faithfulness"]["previous"] == 0.9
    assert q["precision_at_k"]["current"] == 0.4
    assert q["ragas_coverage"] == 0.5
    assert q["ragas_sample_count"] == 1
    assert q["error_rate"]["current"] == 0.5
    assert q["citation_rate"]["current"] == 0.5

    flagged = {f["metric"] for f in q["threshold_flags"]}
    assert flagged == {"faithfulness", "precision_at_k", "error_rate", "citation_rate"}


def test_healthy_quality_produces_no_flags(fake_db):
    fake_db.tables["query_events"] = [
        {"id": "e1", "had_error": False, "source_count": 2, "created_at": _ts(1)},
    ]
    fake_db.tables["metrics_log"] = [
        {
            "id": "m1", "ragas_status": "done", "faithfulness": 0.92,
            "precision_at_k": 0.75, "hit_at_k": True, "created_at": _ts(1),
        },
    ]
    q = compute_weekly_digest_metrics(fake_db, reference_time=REF)["quality"]
    assert q["threshold_flags"] == []


# ── 5. Efficiency & time saved ──────────────────────────────────────────────

def test_efficiency_cache_latency_and_time_saved(fake_db):
    fake_db.tables["query_events"] = [
        {"id": "1", "cache_hit": True, "latency_ms": 10, "had_error": False, "created_at": _ts(1)},
        {"id": "2", "cache_hit": True, "latency_ms": 30, "had_error": False, "created_at": _ts(1)},
        {"id": "3", "cache_hit": False, "latency_ms": 1000, "had_error": False, "created_at": _ts(2)},
        {"id": "4", "cache_hit": False, "latency_ms": 2000, "had_error": True, "created_at": _ts(2)},
        {"id": "p1", "cache_hit": False, "latency_ms": 1500, "had_error": False, "created_at": _ts(9)},
    ]

    eff = compute_weekly_digest_metrics(
        fake_db, reference_time=REF, minutes_saved_per_query=6.0
    )["efficiency"]
    assert eff["cache_hits"]["current"] == 2
    assert eff["cache_misses"]["current"] == 2
    assert eff["cache_hit_rate"]["current"] == 0.5
    assert eff["llm_calls_avoided"]["current"] == 2
    assert eff["avg_cache_hit_latency_ms"] == 20.0
    assert eff["avg_cache_miss_latency_ms"] == 1500.0
    assert eff["p95_latency_ms"]["current"] == 2000.0
    assert eff["answered_queries"] == 3  # excludes had_error=True
    assert eff["estimated_minutes_saved"] == 18.0
    assert eff["estimated_hours_saved"] == 0.3
    assert "6 min saved per answered query" in eff["time_saved_assumption"]


# ── 6. Document health ──────────────────────────────────────────────────────

def test_document_health_retrievals_staleness_and_failures(fake_db):
    fake_db.tables["documents"] = [
        {
            "id": "d-hot", "title": "Hot Policy", "filename": "hot.pdf",
            "department": "HR", "processing_status": "completed", "chunk_count": 5,
            "created_at": _ts(120), "updated_at": _ts(120),
        },
        {
            "id": "d-warm", "title": "Warm Guide", "filename": "warm.pdf",
            "department": "Engineering", "processing_status": "completed", "chunk_count": 4,
            "created_at": _ts(120), "updated_at": _ts(10),  # updated within 90d -> NOT stale
        },
        {
            "id": "d-stale", "title": "Old Manual", "filename": "old.pdf",
            "department": "Operations", "processing_status": "completed", "chunk_count": 3,
            "created_at": _ts(150), "updated_at": _ts(130),  # > 90d, never retrieved -> STALE
        },
        {
            "id": "d-failed", "title": "Scan Fail", "filename": "scan.pdf",
            "department": "Legal", "processing_status": "failed", "chunk_count": 0,
            "created_at": _ts(5), "updated_at": _ts(5),
        },
        {
            "id": "d-zero", "title": "Empty OCR", "filename": "empty.pdf",
            "department": "Legal", "processing_status": "completed", "chunk_count": 0,
            "created_at": _ts(4), "updated_at": _ts(4),
        },
    ]
    fake_db.tables["chat_messages"] = [
        # Two chunks from d-hot in ONE message must count as 1 retrieval
        {
            "id": "a1", "conversation_id": "c1", "role": "assistant", "content": "ans",
            "sources": [{"document_id": "d-hot"}, {"document_id": "d-hot"}],
            "created_at": _ts(1),
        },
        {
            "id": "a2", "conversation_id": "c2", "role": "assistant", "content": "ans",
            "sources": [{"document_id": "d-hot"}],
            "created_at": _ts(2),
        },
    ]

    dh = compute_weekly_digest_metrics(fake_db, reference_time=REF)["document_health"]
    assert dh["total_documents"] == 5
    assert dh["most_retrieved"] == [
        {"id": "d-hot", "title": "Hot Policy", "department": "HR", "retrieval_count": 2}
    ]
    least_ids = [d["id"] for d in dh["least_retrieved"]]
    assert "d-stale" in least_ids and "d-warm" in least_ids
    assert [d["id"] for d in dh["stale_documents_90d"]] == ["d-stale"]
    assert dh["stale_documents_count"] == 1
    assert {d["id"] for d in dh["failed_documents"]} == {"d-failed", "d-zero"}


# ── 7. Legacy metrics_log fallback & no double-counting ─────────────────────

def test_legacy_metrics_log_merged_without_double_counting(fake_db):
    fake_db.tables["profiles"] = [
        {"id": "u-legacy", "role": "employee", "department": "Finance"},
    ]
    fake_db.tables["query_events"] = [
        {
            "id": "qe1", "message_id": "msg-both", "user_id": "u-legacy",
            "user_role": "employee", "user_department": "Finance",
            "cache_hit": True, "latency_ms": 15, "had_error": False,
            "source_count": 1, "low_confidence": False, "created_at": _ts(1),
        },
    ]
    fake_db.tables["metrics_log"] = [
        # Already in query_events -> must NOT be counted twice
        {
            "id": "m-dup", "message_id": "msg-both", "user_id": "u-legacy",
            "response_time_ms": 1500, "had_error": False, "retrieved_chunk_count": 1,
            "hit_at_k": True, "created_at": _ts(1),
        },
        # Legacy previous-week row only in metrics_log -> MUST be included
        {
            "id": "m-old", "message_id": "msg-old", "user_id": "u-legacy",
            "response_time_ms": 800, "had_error": False, "retrieved_chunk_count": 2,
            "hit_at_k": True, "created_at": _ts(9),
        },
    ]

    m = compute_weekly_digest_metrics(fake_db, reference_time=REF)
    assert m["adoption"]["total_queries"] == {"current": 1, "previous": 1, "delta": 0, "pct_change": 0.0}
    assert m["efficiency"]["cache_hits"]["current"] == 1


# ── 8. Daily trends bucket counts ───────────────────────────────────────────

def test_daily_trends_buckets_align_with_period_totals(fake_db):
    fake_db.tables["query_events"] = [
        {"id": "c1", "cache_hit": True, "latency_ms": 20, "had_error": False, "created_at": _ts(1)},
        {"id": "c2", "cache_hit": False, "latency_ms": 500, "had_error": True, "created_at": _ts(3)},
        {"id": "p1", "cache_hit": False, "latency_ms": 400, "had_error": False, "created_at": _ts(10)},
    ]
    trends = compute_weekly_digest_metrics(fake_db, reference_time=REF)["daily_trends"]
    assert len(trends) == 14
    assert sum(d["queries"] for d in trends if d["period"] == "current") == 2
    assert sum(d["queries"] for d in trends if d["period"] == "previous") == 1


# ── 9. Security aggregation + real auth 401/403 audit hooks ─────────────────

def test_security_metrics_aggregation(fake_db):
    fake_db.tables["audit_events"] = [
        {"event_type": "auth_rejected", "reason": "invalid_or_expired_token", "created_at": _ts(1)},
        {
            "event_type": "access_denied", "actor_label": "Jordan Lee", "actor_role": "student",
            "resource_type": "endpoint", "resource_name": "/api/metrics/summary",
            "reason": "admin_required", "created_at": _ts(1),
        },
        {
            "event_type": "document_upload", "actor_label": "Rachel Collins (Admin)", "actor_role": "admin",
            "resource_type": "document", "resource_id": "d1", "resource_name": "Leave Policy",
            "reason": "completed", "created_at": _ts(2),
        },
        {
            "event_type": "document_delete", "actor_label": "Rachel Collins (Admin)", "actor_role": "admin",
            "resource_type": "document", "resource_id": "d2", "resource_name": "Old Draft",
            "reason": "deleted", "created_at": _ts(2),
        },
        {"event_type": "access_denied", "created_at": _ts(9)},
    ]

    sec = compute_weekly_digest_metrics(fake_db, reference_time=REF)["security"]
    assert sec["auth_rejected_count"]["current"] == 1
    assert sec["access_denied_count"] == {"current": 1, "previous": 1, "delta": 0, "pct_change": 0.0}
    assert sec["document_uploads_count"]["current"] == 1
    assert sec["document_deletes_count"]["current"] == 1
    assert len(sec["recent_document_activity"]) == 2
    assert sec["recent_document_activity"][0]["actor_label"] == "Rachel Collins (Admin)"
    assert sec["recent_access_denied"][0]["reason"] == "admin_required"


def test_auth_401_and_require_admin_403_write_audit_events(fake_db):
    from app.dependencies import get_supabase_client
    from app.main import app

    app.dependency_overrides[get_supabase_client] = lambda: fake_db
    try:
        tc = TestClient(app)

        # Invalid JWT -> 401 -> auth_rejected
        r401 = tc.get("/api/metrics/summary", headers={"Authorization": "Bearer not-a-valid-jwt"})
        assert r401.status_code == 401

        # Student calling admin endpoint -> 403 -> access_denied
        r403 = tc.get("/api/metrics/summary", headers={"Authorization": "Bearer demo-token-student"})
        assert r403.status_code == 403

        events = fake_db.tables.get("audit_events", [])
        assert [(e["event_type"], e["reason"]) for e in events] == [
            ("auth_rejected", "invalid_or_expired_token"),
            ("access_denied", "admin_required"),
        ]
        assert events[1]["actor_role"] == "student"
        assert events[1]["resource_name"] == "/api/metrics/summary"
    finally:
        app.dependency_overrides.clear()
