"""Tests for job idempotency, APScheduler cron/lifecycle, daily threshold alerts,
and admin-only /api/admin/reports endpoints.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.services import digest_job_service, scheduler_service

REF = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


def _seed_sample_activity(fake_db, ref: datetime = REF) -> None:
    fake_db.tables["query_events"] = [
        {
            "id": "e1", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Leave policy?", "cache_hit": False, "latency_ms": 800,
            "had_error": False, "source_count": 1, "low_confidence": False,
            "created_at": (ref - timedelta(hours=2)).isoformat(),
        },
    ]


# ── 1. Weekly Digest Job Idempotency ────────────────────────────────────────

def test_weekly_digest_job_idempotency_no_duplicate_send(fake_db, tmp_path, monkeypatch):
    _seed_sample_activity(fake_db)
    email_calls = []

    def fake_email(*args, **kwargs):
        email_calls.append(kwargs.get("pdf_filename"))
        return {"status": "sent", "provider": "smtp", "recipients": ["admin@example.com"], "error": None}

    monkeypatch.setattr("app.services.report_generator.send_report_email", fake_email)
    monkeypatch.setattr(
        "app.services.report_generator.send_webhook_notification",
        lambda *a, **kw: {"status": "skipped"},
    )

    r1 = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="scheduled", reference_time=REF, output_dir=tmp_path,
    )
    assert r1["status"] == "completed"
    assert r1["already_ran"] is False
    assert r1["email_status"] == "sent"
    assert len(email_calls) == 1
    assert len(fake_db.tables["reports"]) == 1

    # Rerunning the same week must skip and NOT send a duplicate email/report
    r2 = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="manual", reference_time=REF, output_dir=tmp_path,
    )
    assert r2["status"] == "skipped"
    assert r2["already_ran"] is True
    assert r2["report_id"] == r1["report_id"]
    assert r2["email_status"] == "skipped"
    assert len(email_calls) == 1
    assert len(fake_db.tables["reports"]) == 1
    assert [jr["status"] for jr in fake_db.tables["job_runs"]] == ["completed", "skipped"]


def test_weekly_digest_job_force_rerun_suppresses_duplicate_delivery(fake_db, tmp_path, monkeypatch):
    _seed_sample_activity(fake_db)
    email_calls = []
    webhook_calls = []

    monkeypatch.setattr(
        "app.services.report_generator.send_report_email",
        lambda *a, **kw: (email_calls.append(1) or {"status": "sent", "recipients": ["a@b.com"]}),
    )
    monkeypatch.setattr(
        "app.services.report_generator.send_webhook_notification",
        lambda *a, **kw: (webhook_calls.append(1) or {"status": "sent"}),
    )

    r1 = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="scheduled", reference_time=REF, output_dir=tmp_path,
    )
    assert r1["status"] == "completed"
    assert len(email_calls) == 1 and len(webhook_calls) == 1

    # force=True regenerates report but suppresses duplicate email/webhook delivery
    r2 = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="manual", reference_time=REF, force=True, output_dir=tmp_path,
    )
    assert r2["status"] == "completed"
    assert r2["email_status"] == "skipped"
    assert r2["webhook_status"] == "skipped"
    assert len(email_calls) == 1 and len(webhook_calls) == 1
    assert len(fake_db.tables["reports"]) == 2


def test_weekly_digest_job_allows_retry_after_failure(fake_db, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("transient db error")

    monkeypatch.setattr(digest_job_service, "compute_weekly_digest_metrics", boom)
    r_fail = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="scheduled", reference_time=REF, output_dir=tmp_path,
    )
    assert r_fail["status"] == "failed"
    assert "transient db error" in r_fail["error"]
    assert fake_db.tables["job_runs"][0]["status"] == "failed"

    monkeypatch.undo()
    _seed_sample_activity(fake_db)
    r_ok = digest_job_service.run_weekly_digest_job(
        fake_db, trigger="manual", reference_time=REF, output_dir=tmp_path,
    )
    assert r_ok["status"] == "completed"
    assert len(fake_db.tables["reports"]) == 1


# ── 2. Daily Threshold Alert Idempotency ────────────────────────────────────

def test_daily_threshold_alert_triggers_once_per_day(fake_db, monkeypatch):
    fake_db.tables["query_events"] = [
        {"id": "1", "had_error": True, "created_at": (REF - timedelta(hours=1)).isoformat()},
        {"id": "2", "had_error": False, "created_at": (REF - timedelta(hours=2)).isoformat()},
    ]
    alert_calls = []

    def fake_alert(alerts, *, window_label=""):
        alert_calls.append((alerts, window_label))
        return {"email_status": "skipped", "webhook_status": "sent"}

    monkeypatch.setattr(digest_job_service, "send_threshold_alert", fake_alert)

    a1 = digest_job_service.run_daily_threshold_alert(fake_db, trigger="scheduled", reference_time=REF)
    assert a1["status"] == "completed"
    assert len(a1["alerts"]) == 1 and a1["alerts"][0]["metric"] == "error_rate"
    assert len(alert_calls) == 1

    # Second run on same UTC day must skip and not re-alert
    a2 = digest_job_service.run_daily_threshold_alert(fake_db, trigger="manual", reference_time=REF)
    assert a2["status"] == "skipped" and a2["already_ran"] is True
    assert len(alert_calls) == 1


# ── 3. APScheduler Cron Parsing & Lifecycle ─────────────────────────────────

def test_scheduler_parse_cron_and_start_stop(monkeypatch):
    parsed = scheduler_service.parse_cron_expression("0 8 * * mon")
    assert parsed == {"minute": "0", "hour": "8", "day": "*", "month": "*", "day_of_week": "mon"}

    with pytest.raises(ValueError):
        scheduler_service.parse_cron_expression("0 8 *")

    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(settings, "DAILY_ALERT_ENABLED", True)
    try:
        started = scheduler_service.start_scheduler()
        assert started is True
        status = scheduler_service.get_scheduler_status()
        assert status["running"] is True
        job_ids = {j["id"] for j in status["jobs"]}
        assert job_ids == {"weekly_digest", "daily_threshold_alert"}
        assert all(j["next_run_time"] is not None for j in status["jobs"])
    finally:
        scheduler_service.stop_scheduler()
    assert scheduler_service.get_scheduler_status()["running"] is False


# ── 4. Admin Reports Endpoints (RBAC + Run + View + Download) ───────────────

def test_admin_reports_endpoints_auth_and_end_to_end(fake_db, tmp_path, monkeypatch):
    from app.dependencies import get_supabase_client
    from app.main import app

    _seed_sample_activity(fake_db, ref=datetime.now(timezone.utc))
    monkeypatch.setattr(settings, "REPORTS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    monkeypatch.setattr(settings, "WEBHOOK_URL", "")
    app.dependency_overrides[get_supabase_client] = lambda: fake_db

    try:
        tc = TestClient(app)
        student_hdr = {"Authorization": "Bearer demo-token-student"}
        admin_hdr = {"Authorization": "Bearer demo-token-admin"}

        # Non-admin blocked on all new endpoints
        assert tc.post("/api/admin/reports/weekly/run", headers=student_hdr).status_code == 403
        assert tc.post("/api/admin/reports/alerts/daily/run", headers=student_hdr).status_code == 403
        assert tc.get("/api/admin/reports", headers=student_hdr).status_code == 403
        assert tc.get("/api/admin/reports/status", headers=student_hdr).status_code == 403

        # Admin manual run
        run1 = tc.post("/api/admin/reports/weekly/run", headers=admin_hdr)
        assert run1.status_code == 200
        body1 = run1.json()
        assert body1["status"] == "completed" and body1["already_ran"] is False
        report_id = body1["report_id"]

        # Duplicate manual run same week is idempotent (skipped)
        run2 = tc.post("/api/admin/reports/weekly/run", headers=admin_hdr)
        assert run2.status_code == 200
        assert run2.json()["status"] == "skipped" and run2.json()["already_ran"] is True

        # List reports
        lst = tc.get("/api/admin/reports", headers=admin_hdr)
        assert lst.status_code == 200
        items = lst.json()
        assert len(items) == 1
        assert items[0]["id"] == report_id
        assert items[0]["highlights"]["total_queries"] == 1

        # Detail
        detail = tc.get(f"/api/admin/reports/{report_id}", headers=admin_hdr)
        assert detail.status_code == 200
        assert detail.json()["metrics_json"]["adoption"]["total_queries"]["current"] == 1

        # Status
        st = tc.get("/api/admin/reports/status", headers=admin_hdr)
        assert st.status_code == 200
        assert len(st.json()["recent_job_runs"]) == 2

        # HTML view
        html_resp = tc.get(f"/api/admin/reports/{report_id}/html", headers=admin_hdr)
        assert html_resp.status_code == 200
        assert "EKMS Weekly Operations" in html_resp.text

        # PDF download from disk, then verify on-the-fly regeneration when disk file is absent
        pdf_resp1 = tc.get(f"/api/admin/reports/{report_id}/pdf", headers=admin_hdr)
        assert pdf_resp1.status_code == 200
        assert pdf_resp1.headers["content-type"].startswith("application/pdf")
        assert pdf_resp1.content.startswith(b"%PDF-")

        Path(fake_db.tables["reports"][0]["pdf_path"]).unlink()
        pdf_resp2 = tc.get(f"/api/admin/reports/{report_id}/pdf", headers=admin_hdr)
        assert pdf_resp2.status_code == 200
        assert pdf_resp2.content.startswith(b"%PDF-")

        assert tc.get("/api/admin/reports/does-not-exist", headers=admin_hdr).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_weekly_run_supports_past_reference_date_and_latest_activity(fake_db, tmp_path, monkeypatch):
    from app.dependencies import get_supabase_client
    from app.main import app

    # Seed historical October queries only in metrics_log (no current-week activity)
    fake_db.tables["query_events"] = []
    fake_db.tables["metrics_log"] = [
        {
            "id": "old-1", "message_id": "m-old-1", "user_id": "u-old",
            "question": "What is CDC Score?", "precision_at_k": 0.75, "recall_at_k": 1.0,
            "mrr": 1.0, "hit_at_k": True, "faithfulness": 0.88, "ragas_status": "done",
            "retrieved_chunk_count": 4, "response_time_ms": 1200, "had_error": False,
            "created_at": "2026-10-25T11:49:12+00:00",
        },
        {
            "id": "old-2", "message_id": "m-old-2", "user_id": "u-old",
            "question": "Attendance rule?", "precision_at_k": 0.50, "recall_at_k": 0.8,
            "mrr": 1.0, "hit_at_k": True, "faithfulness": 0.90, "ragas_status": "done",
            "retrieved_chunk_count": 3, "response_time_ms": 1000, "had_error": False,
            "created_at": "2026-10-24T10:00:00+00:00",
        },
    ]
    monkeypatch.setattr(settings, "REPORTS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    monkeypatch.setattr(settings, "WEBHOOK_URL", "")
    app.dependency_overrides[get_supabase_client] = lambda: fake_db

    try:
        tc = TestClient(app)
        admin_hdr = {"Authorization": "Bearer demo-token-admin"}

        # Invalid date format -> 400
        assert tc.post("/api/admin/reports/weekly/run?reference_date=bad-date", headers=admin_hdr).status_code == 400

        # Auto-anchor to latest past activity -> builds 2026-W43 with the 2 historical queries
        res_latest = tc.post("/api/admin/reports/weekly/run?use_latest_activity=true", headers=admin_hdr)
        assert res_latest.status_code == 200
        body = res_latest.json()
        assert body["status"] == "completed"
        assert body["week_key"] == "2026-W43"

        detail = tc.get(f"/api/admin/reports/{body['report_id']}", headers=admin_hdr).json()
        assert detail["metrics_json"]["adoption"]["total_queries"]["current"] == 2
        assert detail["metrics_json"]["quality"]["faithfulness"]["current"] == 0.89

        # Explicit reference_date for same week -> idempotent skip unless force=true
        res_date = tc.post("/api/admin/reports/weekly/run?reference_date=2026-10-25", headers=admin_hdr)
        assert res_date.status_code == 200
        assert res_date.json()["status"] == "skipped" and res_date.json()["already_ran"] is True
    finally:
        app.dependency_overrides.clear()


def test_seed_demo_data_populates_empty_db_and_is_idempotent(fake_db):
    import seed_demo

    r1 = seed_demo.seed_demo_data(fake_db, index_vectors=False)
    assert r1["seeded"] is True
    assert r1["documents_inserted"] == 2
    assert r1["query_events_inserted"] == 9
    assert len(fake_db.tables["audit_events"]) == 2

    # Second run without --force detects existing data and skips cleanly
    r2 = seed_demo.seed_demo_data(fake_db, index_vectors=False)
    assert r2 == {"seeded": False, "reason": "existing_activity_present"}
    assert len(fake_db.tables["query_events"]) == 9
