"""Admin-only endpoints for weekly digest reports and background job runs."""

import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import HTMLResponse

from app.dependencies import get_supabase_client
from app.middleware.auth import require_admin
from app.services.digest_job_service import run_daily_threshold_alert, run_weekly_digest_job
from app.services.digest_metrics_service import _in_window, _parse_iso, _safe_fetch, find_latest_activity_time
from app.services.report_generator import (
    render_html_report,
    render_pdf_report,
    render_trend_charts,
)
from app.services.scheduler_service import get_scheduler_status

router = APIRouter(tags=["Admin Reports"])
logger = logging.getLogger(__name__)


def _extract_highlights(metrics: Dict[str, Any]) -> Dict[str, Any]:
    adoption = metrics.get("adoption") or {}
    quality = metrics.get("quality") or {}
    efficiency = metrics.get("efficiency") or {}
    return {
        "total_queries": (adoption.get("total_queries") or {}).get("current"),
        "active_users": (adoption.get("active_users") or {}).get("current"),
        "cache_hit_rate": (efficiency.get("cache_hit_rate") or {}).get("current"),
        "faithfulness": (quality.get("faithfulness") or {}).get("current"),
        "error_rate": (quality.get("error_rate") or {}).get("current"),
        "threshold_alerts_count": len(quality.get("threshold_flags") or []),
    }


def _fetch_report_or_404(supabase, report_id: str) -> Dict[str, Any]:
    resp = supabase.table("reports").select("*").eq("id", report_id).limit(1).execute()
    if not resp.data:
        raise HTTPException(status_code=404, detail="Report not found")
    return resp.data[0]


def _resolve_reference_time(
    supabase,
    reference_date: Optional[str],
    use_latest_activity: bool,
) -> Optional[datetime]:
    if reference_date:
        raw = reference_date.strip()
        if len(raw) == 10:
            try:
                d = date.fromisoformat(raw)
                return datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid reference_date; expected YYYY-MM-DD or ISO-8601 datetime.")
        dt = _parse_iso(raw)
        if dt is None:
            raise HTTPException(status_code=400, detail="Invalid reference_date; expected YYYY-MM-DD or ISO-8601 datetime.")
        return dt

    if use_latest_activity:
        now = datetime.now(timezone.utc)
        week_start = now - timedelta(days=7)
        since_pad = (week_start - timedelta(days=1)).isoformat()
        recent_qe = _safe_fetch(
            lambda: supabase.table("query_events").select("created_at").gte("created_at", since_pad).execute(),
            "recent_query_events",
        )
        recent_ml = _safe_fetch(
            lambda: supabase.table("metrics_log").select("created_at").gte("created_at", since_pad).execute(),
            "recent_metrics_log",
        )
        has_recent = any(_in_window(r.get("created_at"), week_start, now) for r in (recent_qe + recent_ml))
        if not has_recent:
            latest_dt = find_latest_activity_time(supabase)
            if latest_dt is not None:
                return latest_dt + timedelta(seconds=1)
    return None


@router.post("/weekly/run")
async def trigger_weekly_digest(
    force: bool = Query(False, description="Re-generate report for an already-completed week (never re-sends email/webhook)."),
    reference_date: Optional[str] = Query(None, description="Optional YYYY-MM-DD or ISO-8601 timestamp to anchor the 7-day window (for past data/demos)."),
    use_latest_activity: bool = Query(False, description="If no queries exist in the last 7 days, anchor the window to the latest logged query."),
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Manually trigger the weekly digest job."""
    ref_time = _resolve_reference_time(supabase, reference_date, use_latest_activity)
    result = run_weekly_digest_job(supabase, trigger="manual", reference_time=ref_time, force=force)
    if result.get("status") == "failed":
        raise HTTPException(status_code=500, detail=result.get("error") or "Weekly digest failed")
    return result


@router.post("/alerts/daily/run")
async def trigger_daily_alert(
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Manually run the lightweight daily threshold alert check."""
    result = run_daily_threshold_alert(supabase, trigger="manual")
    if result.get("status") == "failed":
        raise HTTPException(status_code=500, detail=result.get("error") or "Daily alert check failed")
    return result


@router.get("/status")
async def get_reports_job_status(
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Return APScheduler status and recent job_runs history."""
    recent_runs: List[Dict[str, Any]] = []
    try:
        resp = (
            supabase.table("job_runs")
            .select("*")
            .order("started_at", desc=True)
            .limit(15)
            .execute()
        )
        recent_runs = resp.data or []
    except Exception as e:
        logger.warning(f"[AdminReports] Failed to fetch job_runs: {e}")

    return {
        "scheduler": get_scheduler_status(),
        "recent_job_runs": recent_runs,
    }


@router.get("")
@router.get("/")
async def list_reports(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. List historical weekly digest reports (newest first)."""
    try:
        resp = (
            supabase.table("reports")
            .select(
                "id, week_key, period_start, period_end, period_label, metrics_json, "
                "executive_summary, recommendations, summary_source, email_status, "
                "webhook_status, created_at"
            )
            .order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
    except Exception as e:
        logger.warning(f"[AdminReports] Failed listing reports: {e}")
        return []

    items = []
    for row in resp.data or []:
        metrics = row.get("metrics_json") or {}
        items.append({
            "id": row.get("id"),
            "week_key": row.get("week_key"),
            "period_start": row.get("period_start"),
            "period_end": row.get("period_end"),
            "period_label": row.get("period_label"),
            "executive_summary": row.get("executive_summary"),
            "recommendations": row.get("recommendations") or [],
            "summary_source": row.get("summary_source"),
            "email_status": row.get("email_status"),
            "webhook_status": row.get("webhook_status"),
            "created_at": row.get("created_at"),
            "highlights": _extract_highlights(metrics),
        })
    return items


@router.get("/{report_id}")
async def get_report_detail(
    report_id: str,
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Fetch full metadata and computed metrics JSON for one report."""
    row = _fetch_report_or_404(supabase, report_id)
    return {
        "id": row.get("id"),
        "week_key": row.get("week_key"),
        "period_start": row.get("period_start"),
        "period_end": row.get("period_end"),
        "period_label": row.get("period_label"),
        "metrics_json": row.get("metrics_json") or {},
        "executive_summary": row.get("executive_summary"),
        "recommendations": row.get("recommendations") or [],
        "summary_source": row.get("summary_source"),
        "email_status": row.get("email_status"),
        "email_recipients": row.get("email_recipients") or [],
        "webhook_status": row.get("webhook_status"),
        "created_at": row.get("created_at"),
    }


@router.get("/{report_id}/html")
async def get_report_html(
    report_id: str,
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Return the HTML report for viewing in a modal or new tab."""
    row = _fetch_report_or_404(supabase, report_id)
    html_content = row.get("html_content")
    if not html_content and row.get("html_path"):
        p = Path(row["html_path"])
        if p.is_file():
            html_content = p.read_text(encoding="utf-8")
    if not html_content:
        metrics = row.get("metrics_json") or {}
        summary_data = {
            "summary": row.get("executive_summary") or "",
            "recommendations": row.get("recommendations") or [],
            "source": row.get("summary_source") or "fallback",
        }
        charts = render_trend_charts(metrics)
        html_content = render_html_report(metrics, summary_data, charts)
    return HTMLResponse(content=html_content)


@router.get("/{report_id}/pdf")
async def download_report_pdf(
    report_id: str,
    current_user: dict = Depends(require_admin),
    supabase=Depends(get_supabase_client),
):
    """Admin only. Download the PDF version of a report (regenerates if disk file is missing)."""
    row = _fetch_report_or_404(supabase, report_id)
    week_key = row.get("week_key") or "report"

    pdf_bytes = None
    if row.get("pdf_path"):
        p = Path(row["pdf_path"])
        if p.is_file():
            pdf_bytes = p.read_bytes()

    if pdf_bytes is None:
        metrics = row.get("metrics_json") or {}
        summary_data = {
            "summary": row.get("executive_summary") or "",
            "recommendations": row.get("recommendations") or [],
            "source": row.get("summary_source") or "fallback",
        }
        charts = render_trend_charts(metrics)
        pdf_bytes = render_pdf_report(metrics, summary_data, charts)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="weekly_digest_{week_key}.pdf"'},
    )
