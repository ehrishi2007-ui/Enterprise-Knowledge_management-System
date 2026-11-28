"""Report delivery helpers (SMTP, Resend free tier, and Slack/Discord webhooks).

All delivery functions fail softly and return structured status dicts without
printing secrets, passwords, or API keys.
"""

import base64
import logging
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


def _fmt_pct(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.1f}%"


def send_report_email(
    subject: str,
    html_content: str,
    pdf_bytes: bytes,
    pdf_filename: str,
    *,
    recipients: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Email the weekly report (HTML body + PDF attachment) via SMTP or Resend."""
    to_addrs = [r.strip() for r in (recipients if recipients is not None else settings.report_recipients_list) if r and r.strip()]
    from_email = (settings.SMTP_FROM_EMAIL or settings.SMTP_USERNAME or "").strip()
    smtp_host = (settings.SMTP_HOST or "").strip()
    resend_key = (settings.RESEND_API_KEY or "").strip()

    if not to_addrs or (not smtp_host and not resend_key) or not from_email:
        logger.info("[ReportDelivery] Email not configured; skipping email delivery.")
        return {
            "status": "skipped",
            "provider": None,
            "recipients": [],
            "error": None,
            "reason": "email_not_configured",
        }

    provider = "smtp" if smtp_host else "resend"
    try:
        if smtp_host:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = from_email
            msg["To"] = ", ".join(to_addrs)
            msg.set_content("Your EKMS weekly digest report is attached as a PDF and included as HTML.")
            msg.add_alternative(html_content, subtype="html")
            msg.add_attachment(
                pdf_bytes,
                maintype="application",
                subtype="pdf",
                filename=pdf_filename,
            )

            port = int(settings.SMTP_PORT or 587)
            if port == 465:
                with smtplib.SMTP_SSL(smtp_host, port, timeout=20) as server:
                    if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                        server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, port, timeout=20) as server:
                    if settings.SMTP_USE_TLS:
                        server.starttls()
                    if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                        server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                    server.send_message(msg)

            logger.info(f"[ReportDelivery] Sent weekly report via SMTP to {len(to_addrs)} recipient(s).")
            return {"status": "sent", "provider": "smtp", "recipients": to_addrs, "error": None}

        # Resend API
        payload = {
            "from": from_email,
            "to": to_addrs,
            "subject": subject,
            "html": html_content,
            "attachments": [
                {
                    "filename": pdf_filename,
                    "content": base64.b64encode(pdf_bytes).decode("ascii"),
                }
            ],
        }
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}"},
            json=payload,
            timeout=20.0,
        )
        resp.raise_for_status()
        logger.info(f"[ReportDelivery] Sent weekly report via Resend to {len(to_addrs)} recipient(s).")
        return {"status": "sent", "provider": "resend", "recipients": to_addrs, "error": None}
    except Exception as e:
        logger.warning(f"[ReportDelivery] Email delivery failed ({provider}): {type(e).__name__}")
        return {
            "status": "failed",
            "provider": provider,
            "recipients": to_addrs,
            "error": f"{type(e).__name__}: {str(e)[:160]}",
        }


def send_webhook_notification(
    metrics: Dict[str, Any],
    summary_data: Dict[str, Any],
    *,
    report_id: Optional[str] = None,
    webhook_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Post a concise summary + admin link to Slack or Discord if WEBHOOK_URL is configured."""
    url = (webhook_url if webhook_url is not None else settings.WEBHOOK_URL or "").strip()
    if not url:
        return {"status": "skipped", "reason": "webhook_not_configured", "error": None}

    period = metrics.get("period", {})
    adoption = metrics.get("adoption", {})
    quality = metrics.get("quality", {})
    efficiency = metrics.get("efficiency", {})

    total_q = adoption.get("total_queries", {})
    q_cur = total_q.get("current", 0)
    q_delta = total_q.get("delta")
    delta_str = f" ({q_delta:+d} WoW)" if isinstance(q_delta, int) else ""

    faith = _fmt_pct((quality.get("faithfulness") or {}).get("current"))
    pak = _fmt_pct((quality.get("precision_at_k") or {}).get("current"))
    err = _fmt_pct((quality.get("error_rate") or {}).get("current"))
    hit_rate = _fmt_pct((efficiency.get("cache_hit_rate") or {}).get("current"))
    flags_count = len(quality.get("threshold_flags") or [])

    summary_snippet = (summary_data.get("summary") or "").strip()
    if len(summary_snippet) > 350:
        summary_snippet = summary_snippet[:347] + "..."

    base_url = (settings.APP_BASE_URL or "http://localhost:5173").rstrip("/")
    admin_link = f"{base_url}/admin/reports"

    lines = [
        f"**EKMS Weekly Digest — {period.get('label') or period.get('week_key', 'Weekly')}**",
        f"- Queries: {q_cur}{delta_str} | Cache Hit Rate: {hit_rate} | Alerts: {flags_count}",
        f"- Faithfulness: {faith} | Precision@K: {pak} | Error Rate: {err}",
    ]
    if summary_snippet:
        lines.append(f"- Summary: {summary_snippet}")
    lines.append(f"- View full report: {admin_link}")
    text = "\n".join(lines)

    url_lower = url.lower()
    if "discord.com/api/webhooks" in url_lower or "discordapp.com/api/webhooks" in url_lower:
        payload = {"content": text}
    else:
        payload = {"text": text}

    try:
        resp = httpx.post(url, json=payload, timeout=15.0)
        resp.raise_for_status()
        logger.info("[ReportDelivery] Posted weekly digest summary to webhook.")
        return {"status": "sent", "error": None}
    except Exception as e:
        logger.warning(f"[ReportDelivery] Webhook post failed: {type(e).__name__}")
        return {"status": "failed", "error": f"{type(e).__name__}: {str(e)[:160]}"}


def send_threshold_alert(
    alerts: List[Dict[str, Any]],
    *,
    window_label: str = "Last 24 hours",
) -> Dict[str, Any]:
    """Send a lightweight daily threshold alert via webhook and/or email."""
    if not alerts:
        return {"email_status": "skipped", "webhook_status": "skipped", "reason": "no_alerts"}

    base_url = (settings.APP_BASE_URL or "http://localhost:5173").rstrip("/")
    admin_link = f"{base_url}/admin/reports"
    lines = [f"**EKMS Daily Quality Alert ({window_label})**"]
    for a in alerts:
        lines.append(f"- {a.get('message', '')}")
    lines.append(f"- Review metrics & reports: {admin_link}")
    text = "\n".join(lines)

    # Webhook delivery
    webhook_status = "skipped"
    url = (settings.WEBHOOK_URL or "").strip()
    if url:
        url_lower = url.lower()
        payload = (
            {"content": text}
            if ("discord.com/api/webhooks" in url_lower or "discordapp.com/api/webhooks" in url_lower)
            else {"text": text}
        )
        try:
            resp = httpx.post(url, json=payload, timeout=15.0)
            resp.raise_for_status()
            webhook_status = "sent"
        except Exception as e:
            logger.warning(f"[ReportDelivery] Alert webhook failed: {type(e).__name__}")
            webhook_status = "failed"

    # Lightweight email delivery (no PDF attachment)
    email_status = "skipped"
    to_addrs = settings.report_recipients_list
    from_email = (settings.SMTP_FROM_EMAIL or settings.SMTP_USERNAME or "").strip()
    smtp_host = (settings.SMTP_HOST or "").strip()
    resend_key = (settings.RESEND_API_KEY or "").strip()

    if to_addrs and from_email and (smtp_host or resend_key):
        subject = f"EKMS Daily Quality Alert — {window_label}"
        import html as _html
        html_items = "".join(f"<li>{_html.escape(str(a.get('message', '')))}</li>" for a in alerts)
        html_body = (
            f"<h3>EKMS Daily Quality Alert ({window_label})</h3>"
            f"<ul>{html_items}</ul>"
            f'<p><a href="{admin_link}">Open Admin Reports</a></p>'
        )
        try:
            if smtp_host:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = from_email
                msg["To"] = ", ".join(to_addrs)
                msg.set_content(text)
                msg.add_alternative(html_body, subtype="html")
                port = int(settings.SMTP_PORT or 587)
                if port == 465:
                    with smtplib.SMTP_SSL(smtp_host, port, timeout=20) as server:
                        if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                            server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                        server.send_message(msg)
                else:
                    with smtplib.SMTP(smtp_host, port, timeout=20) as server:
                        if settings.SMTP_USE_TLS:
                            server.starttls()
                        if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                            server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                        server.send_message(msg)
            else:
                resp = httpx.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}"},
                    json={"from": from_email, "to": to_addrs, "subject": subject, "html": html_body},
                    timeout=20.0,
                )
                resp.raise_for_status()
            email_status = "sent"
        except Exception as e:
            logger.warning(f"[ReportDelivery] Alert email failed: {type(e).__name__}")
            email_status = "failed"

    return {"email_status": email_status, "webhook_status": webhook_status}
