"""Tests for report generation (Gemini summary + fallback, matplotlib charts,
HTML/PDF output, SMTP/Resend/webhook delivery, and Supabase persistence).
"""

import json
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services import report_delivery_service, report_generator
from app.services.digest_metrics_service import compute_weekly_digest_metrics

REF = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


def _sample_metrics(fake_db) -> dict:
    fake_db.tables["query_events"] = [
        {
            "id": "e1", "user_id": "u1", "user_role": "student", "user_department": "Engineering",
            "question": "Policy & <Leave> details?", "cache_hit": False, "latency_ms": 950,
            "had_error": False, "source_count": 2, "low_confidence": False,
            "created_at": "2026-11-14T10:00:00+00:00",
        },
        {
            "id": "e2", "user_id": "u2", "user_role": "lecturer", "user_department": "HR",
            "question": "Missing <script>alert(1)</script> topic", "cache_hit": True, "latency_ms": 20,
            "had_error": False, "source_count": 0, "low_confidence": True,
            "created_at": "2026-11-14T11:00:00+00:00",
        },
    ]
    fake_db.tables["metrics_log"] = [
        {
            "id": "m1", "ragas_status": "done", "faithfulness": 0.60, "precision_at_k": 0.70,
            "hit_at_k": True, "created_at": "2026-11-14T10:00:00+00:00",
        },
    ]
    fake_db.tables["documents"] = [
        {
            "id": "d1", "title": "R&D <Handbook> & Guide", "filename": "rd.pdf",
            "department": "Engineering", "processing_status": "failed", "chunk_count": 0,
            "created_at": "2026-11-12T09:00:00+00:00", "updated_at": "2026-11-12T09:00:00+00:00",
        },
    ]
    return compute_weekly_digest_metrics(fake_db, reference_time=REF)


# ── 1. Executive Summary ────────────────────────────────────────────────────

def test_executive_summary_parses_fenced_json_from_llm(fake_db):
    metrics = _sample_metrics(fake_db)
    seen_prompts = []

    def fake_llm(prompt: str) -> str:
        seen_prompts.append(prompt)
        return """```json
{
  "summary": "EKMS answered 2 queries across 2 users this week. Cache hit rate was 50.0% with 1 LLM call avoided. Faithfulness averaged 60.0%, triggering 1 threshold alert.",
  "recommendations": [
    "Reprocess R&D Handbook & Guide to resolve its OCR failure.",
    "Add documentation covering the low-confidence query."
  ]
}
```"""

    res = report_generator.generate_executive_summary(metrics, llm_fn=fake_llm)
    assert res["source"] == "gemini"
    assert "2 queries" in res["summary"]
    assert len(res["recommendations"]) == 2
    assert "u1" not in seen_prompts[0] and "u2" not in seen_prompts[0]
    assert "2026-W46" in seen_prompts[0]


def test_executive_summary_falls_back_on_llm_error_or_bad_json(fake_db):
    metrics = _sample_metrics(fake_db)

    res_bad = report_generator.generate_executive_summary(metrics, llm_fn=lambda _: "not json at all")
    assert res_bad["source"] == "fallback"
    assert "2 queries" in res_bad["summary"]
    assert len(res_bad["recommendations"]) >= 2

    def boom(_):
        raise RuntimeError("quota exceeded")

    res_err = report_generator.generate_executive_summary(metrics, llm_fn=boom)
    assert res_err["source"] == "fallback"
    assert len(res_err["recommendations"]) >= 2


# ── 2. Matplotlib Charts ────────────────────────────────────────────────────

def test_render_trend_charts_populated_and_empty(fake_db):
    png_magic = b"\x89PNG\r\n\x1a\n"

    charts_pop = report_generator.render_trend_charts(_sample_metrics(fake_db))
    assert set(charts_pop.keys()) == {"usage_cache", "quality_latency"}
    assert charts_pop["usage_cache"].startswith(png_magic)
    assert charts_pop["quality_latency"].startswith(png_magic)

    empty_metrics = compute_weekly_digest_metrics(type(fake_db)(), reference_time=REF)
    charts_empty = report_generator.render_trend_charts(empty_metrics)
    assert charts_empty["usage_cache"].startswith(png_magic)
    assert charts_empty["quality_latency"].startswith(png_magic)


# ── 3. HTML & PDF Rendering ─────────────────────────────────────────────────

def test_render_html_report_contains_all_sections_and_escapes_html(fake_db):
    metrics = _sample_metrics(fake_db)
    summary = report_generator._build_fallback_summary(metrics)
    charts = report_generator.render_trend_charts(metrics)

    html_out = report_generator.render_html_report(
        metrics, summary, charts, job_meta={"status": "completed", "trigger": "manual"},
    )
    for heading in (
        "1. Executive Summary",
        "2. Adoption &amp; Usage",
        "3. Knowledge Gaps",
        "4. Answer Quality &amp; Trust",
        "5. Efficiency &amp; Cost",
        "6. Document Health",
        "7. Security &amp; Access",
        "8. Operations Footer",
    ):
        assert heading in html_out
    assert "data:image/png;base64," in html_out
    assert "MINUTES_SAVED_PER_QUERY" in html_out
    assert "Quality &amp; Reliability Threshold Alerts" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out


def test_render_pdf_report_valid_pdf_with_special_xml_chars_and_empty_metrics(fake_db):
    metrics = _sample_metrics(fake_db)
    summary = report_generator._build_fallback_summary(metrics)
    charts = report_generator.render_trend_charts(metrics)

    pdf_bytes = report_generator.render_pdf_report(metrics, summary, charts)
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 1000

    empty_metrics = compute_weekly_digest_metrics(type(fake_db)(), reference_time=REF)
    empty_pdf = report_generator.render_pdf_report(
        empty_metrics,
        report_generator._build_fallback_summary(empty_metrics),
        report_generator.render_trend_charts(empty_metrics),
    )
    assert empty_pdf.startswith(b"%PDF-")


# ── 4. Delivery (SMTP / Resend / Webhook) ───────────────────────────────────

def test_send_report_email_skips_when_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    monkeypatch.setattr(settings, "REPORT_RECIPIENT_EMAILS", "")
    res = report_delivery_service.send_report_email("Subject", "<p>hi</p>", b"%PDF-", "r.pdf")
    assert res["status"] == "skipped"


def test_send_report_email_smtp_and_failure_handling(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=20):
            sent["host"] = host
            sent["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, pw):
            sent["login"] = (user, pw)

        def send_message(self, msg):
            sent["subject"] = msg["Subject"]
            sent["attachments"] = [p.get_filename() for p in msg.iter_attachments()]

    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "bot@example.com")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "app-pw")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "bot@example.com")
    monkeypatch.setattr(settings, "REPORT_RECIPIENT_EMAILS", "admin@example.com")
    monkeypatch.setattr(report_delivery_service.smtplib, "SMTP", FakeSMTP)

    res = report_delivery_service.send_report_email("Weekly", "<h1>Hi</h1>", b"%PDF-1.4", "digest.pdf")
    assert res == {"status": "sent", "provider": "smtp", "recipients": ["admin@example.com"], "error": None}
    assert sent["tls"] is True and sent["attachments"] == ["digest.pdf"]

    class BrokenSMTP(FakeSMTP):
        def send_message(self, msg):
            raise OSError("connection refused")

    monkeypatch.setattr(report_delivery_service.smtplib, "SMTP", BrokenSMTP)
    res_err = report_delivery_service.send_report_email("Weekly", "<h1>Hi</h1>", b"%PDF-1.4", "digest.pdf")
    assert res_err["status"] == "failed"
    assert "OSError" in res_err["error"]


def test_send_report_email_resend(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

    def fake_post(url, headers=None, json=None, timeout=20.0):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResp()

    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_123")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "digest@example.com")
    monkeypatch.setattr(settings, "REPORT_RECIPIENT_EMAILS", "a@example.com, b@example.com")
    monkeypatch.setattr(report_delivery_service.httpx, "post", fake_post)

    res = report_delivery_service.send_report_email("Weekly", "<p>Hi</p>", b"%PDF-", "digest.pdf")
    assert res["status"] == "sent" and res["provider"] == "resend"
    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["json"]["to"] == ["a@example.com", "b@example.com"]
    assert captured["json"]["attachments"][0]["filename"] == "digest.pdf"


def test_send_webhook_slack_discord_and_skip(fake_db, monkeypatch):
    metrics = _sample_metrics(fake_db)
    summary = report_generator._build_fallback_summary(metrics)

    monkeypatch.setattr(settings, "WEBHOOK_URL", "")
    assert report_delivery_service.send_webhook_notification(metrics, summary)["status"] == "skipped"

    calls = []

    class FakeResp:
        def raise_for_status(self):
            pass

    def fake_post(url, json=None, timeout=15.0):
        calls.append((url, json))
        return FakeResp()

    monkeypatch.setattr(report_delivery_service.httpx, "post", fake_post)
    res_discord = report_delivery_service.send_webhook_notification(
        metrics, summary, webhook_url="https://discord.com/api/webhooks/123/abc",
    )
    res_slack = report_delivery_service.send_webhook_notification(
        metrics, summary, webhook_url="https://hooks.slack.com/services/T/B/X",
    )
    assert res_discord["status"] == "sent" and "content" in calls[0][1]
    assert res_slack["status"] == "sent" and "text" in calls[1][1]


# ── 5. End-to-End Orchestrator ──────────────────────────────────────────────

def test_generate_and_deliver_report_end_to_end(fake_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    monkeypatch.setattr(settings, "WEBHOOK_URL", "")
    monkeypatch.setattr(settings, "REPORT_RECIPIENT_EMAILS", "")

    metrics = _sample_metrics(fake_db)
    saved = report_generator.generate_and_deliver_report(
        fake_db,
        metrics,
        job_meta={"status": "completed", "trigger": "manual"},
        deliver=True,
        output_dir=tmp_path,
        llm_fn=lambda _: json.dumps({
            "summary": "2 queries processed this week with 50.0% cache hit rate.",
            "recommendations": ["Fix R&D Handbook OCR.", "Expand docs for missing topics."],
        }),
    )

    assert saved["week_key"] == "2026-W46"
    assert saved["summary_source"] == "gemini"
    assert saved["email_status"] == "skipped"
    assert saved["webhook_status"] == "skipped"
    assert Path(saved["html_path"]).exists()
    assert Path(saved["pdf_path"]).read_bytes().startswith(b"%PDF-")
    assert len(fake_db.tables["reports"]) == 1
    assert fake_db.tables["reports"][0]["metrics_json"]["adoption"]["total_queries"]["current"] == 2
