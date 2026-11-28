"""Idempotent job runners for the weekly digest and daily threshold alerts."""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.config import settings
from app.services.cache_service import query_cache
from app.services.digest_metrics_service import (
    _avg,
    _in_window,
    _safe_fetch,
    compute_weekly_digest_metrics,
)
from app.services.report_delivery_service import send_threshold_alert
from app.services.report_generator import generate_and_deliver_report

logger = logging.getLogger(__name__)

TABLE = "job_runs"
WEEKLY_JOB_NAME = "weekly_digest"
DAILY_ALERT_JOB_NAME = "daily_threshold_alert"


def _find_existing_run(
    supabase,
    job_name: str,
    run_key: str,
    statuses: Tuple[str, ...],
) -> Optional[Dict[str, Any]]:
    """Return the most recent matching job_runs row for (job_name, run_key) in `statuses`."""
    try:
        resp = (
            supabase.table(TABLE)
            .select("*")
            .eq("job_name", job_name)
            .eq("run_key", run_key)
            .order("started_at", desc=True)
            .execute()
        )
        for row in resp.data or []:
            if row.get("status") in statuses:
                return row
    except Exception as e:
        logger.warning(f"[DigestJob] Failed checking existing job_runs for {job_name}/{run_key}: {e}")
    return None


def _insert_job_run(supabase, row: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(row)
    row.setdefault("id", str(uuid.uuid4()))
    try:
        resp = supabase.table(TABLE).insert(row).execute()
        return resp.data[0] if resp.data else row
    except Exception as e:
        logger.warning(f"[DigestJob] Failed inserting job_runs row: {e}")
        return row


def _update_job_run(supabase, job_run_id: str, updates: Dict[str, Any]) -> None:
    try:
        supabase.table(TABLE).update(updates).eq("id", job_run_id).execute()
    except Exception as e:
        logger.warning(f"[DigestJob] Failed updating job_runs {job_run_id}: {e}")


def run_weekly_digest_job(
    supabase,
    *,
    trigger: str = "scheduled",
    reference_time: Optional[datetime] = None,
    force: bool = False,
    output_dir: Optional[Path] = None,
    llm_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Run the weekly digest idempotently for the ISO week of `reference_time`.

    - Rerunning the same week without `force=True` skips generation and never sends duplicates.
    - Even with `force=True` (demo re-render), email and webhook delivery are suppressed if a
      completed run already exists for that week.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    ref = (reference_time or now).astimezone(timezone.utc)
    iso_year, iso_week, _ = ref.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    existing = _find_existing_run(supabase, WEEKLY_JOB_NAME, week_key, ("completed", "running"))
    if existing and existing.get("status") == "running":
        skip_row = _insert_job_run(supabase, {
            "job_name": WEEKLY_JOB_NAME,
            "run_key": week_key,
            "trigger_type": trigger,
            "status": "skipped",
            "report_id": existing.get("report_id"),
            "details": {"reason": "already_running"},
            "started_at": now_iso,
            "finished_at": now_iso,
        })
        return {
            "status": "skipped",
            "already_ran": True,
            "week_key": week_key,
            "report_id": existing.get("report_id"),
            "job_run_id": skip_row.get("id"),
            "email_status": "skipped",
            "webhook_status": "skipped",
            "message": f"Weekly digest for {week_key} is already running.",
        }

    already_completed = existing is not None and existing.get("status") == "completed"
    if already_completed and not force:
        skip_row = _insert_job_run(supabase, {
            "job_name": WEEKLY_JOB_NAME,
            "run_key": week_key,
            "trigger_type": trigger,
            "status": "skipped",
            "report_id": existing.get("report_id"),
            "details": {"reason": "already_completed"},
            "started_at": now_iso,
            "finished_at": now_iso,
        })
        return {
            "status": "skipped",
            "already_ran": True,
            "week_key": week_key,
            "report_id": existing.get("report_id"),
            "job_run_id": skip_row.get("id"),
            "email_status": "skipped",
            "webhook_status": "skipped",
            "message": f"Weekly digest for {week_key} already completed; duplicate send prevented.",
        }

    # Strict anti-duplicate delivery guarantee even on forced re-runs
    should_deliver = not already_completed
    effective_run_key = (
        week_key if not already_completed else f"{week_key}:rerun:{now.strftime('%Y%m%dT%H%M%SZ')}"
    )

    run_row = _insert_job_run(supabase, {
        "job_name": WEEKLY_JOB_NAME,
        "run_key": effective_run_key,
        "trigger_type": trigger,
        "status": "running",
        "details": {"week_key": week_key, "forced": bool(force)},
        "started_at": now_iso,
    })
    job_run_id = str(run_row["id"])

    try:
        metrics = compute_weekly_digest_metrics(supabase, reference_time=ref)
        finished_preview = datetime.now(timezone.utc).isoformat()
        job_meta = {
            "status": "completed",
            "trigger": trigger,
            "started_at": now_iso,
            "finished_at": finished_preview,
        }
        saved = generate_and_deliver_report(
            supabase,
            metrics,
            job_meta=job_meta,
            deliver=should_deliver,
            output_dir=output_dir,
            llm_fn=llm_fn,
        )
        try:
            query_cache.purge_expired(supabase)
        except Exception:
            pass

        finished_iso = datetime.now(timezone.utc).isoformat()
        _update_job_run(supabase, job_run_id, {
            "status": "completed",
            "report_id": saved.get("id"),
            "finished_at": finished_iso,
            "details": {
                "week_key": week_key,
                "forced": bool(force),
                "email_status": saved.get("email_status", "skipped"),
                "webhook_status": saved.get("webhook_status", "skipped"),
                "summary_source": saved.get("summary_source", "fallback"),
            },
        })
        return {
            "status": "completed",
            "already_ran": False,
            "week_key": week_key,
            "report_id": saved.get("id"),
            "job_run_id": job_run_id,
            "email_status": saved.get("email_status", "skipped"),
            "webhook_status": saved.get("webhook_status", "skipped"),
            "summary_source": saved.get("summary_source", "fallback"),
            "message": f"Weekly digest for {week_key} generated successfully.",
        }
    except Exception as e:
        err_msg = f"{type(e).__name__}: {str(e)[:450]}"
        logger.error(f"[DigestJob] Weekly digest job failed for {week_key}: {err_msg}", exc_info=True)
        _update_job_run(supabase, job_run_id, {
            "status": "failed",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "error": err_msg,
        })
        return {
            "status": "failed",
            "already_ran": False,
            "week_key": week_key,
            "report_id": None,
            "job_run_id": job_run_id,
            "error": err_msg,
        }


def run_daily_threshold_alert(
    supabase,
    *,
    trigger: str = "scheduled",
    reference_time: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Lightweight daily check: alert only if error rate or faithfulness crossed limits in last 24h."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    ref = (reference_time or now).astimezone(timezone.utc)
    day_key = ref.strftime("%Y-%m-%d")

    existing = _find_existing_run(supabase, DAILY_ALERT_JOB_NAME, day_key, ("completed", "running"))
    if existing:
        return {
            "status": "skipped",
            "already_ran": True,
            "run_key": day_key,
            "alerts": [],
            "message": f"Daily threshold alert for {day_key} already ran.",
        }

    run_row = _insert_job_run(supabase, {
        "job_name": DAILY_ALERT_JOB_NAME,
        "run_key": day_key,
        "trigger_type": trigger,
        "status": "running",
        "started_at": now_iso,
    })
    job_run_id = str(run_row["id"])

    try:
        window_start = ref - timedelta(hours=24)
        since_pad = (window_start - timedelta(days=1)).isoformat()

        raw_events = _safe_fetch(
            lambda: supabase.table("query_events").select("had_error, created_at").gte("created_at", since_pad).execute(),
            "query_events_24h",
        )
        raw_metrics = _safe_fetch(
            lambda: supabase.table("metrics_log").select("faithfulness, ragas_status, created_at").gte("created_at", since_pad).execute(),
            "metrics_log_24h",
        )

        events_24h = [e for e in raw_events if _in_window(e.get("created_at"), window_start, ref)]
        ragas_24h = [
            m for m in raw_metrics
            if m.get("ragas_status") == "done" and _in_window(m.get("created_at"), window_start, ref)
        ]

        alerts: List[Dict[str, Any]] = []
        if events_24h:
            err_rate = sum(1 for e in events_24h if e.get("had_error")) / len(events_24h)
            if err_rate > settings.DIGEST_MAX_ERROR_RATE:
                alerts.append({
                    "metric": "error_rate",
                    "actual": round(err_rate, 4),
                    "threshold": settings.DIGEST_MAX_ERROR_RATE,
                    "message": (
                        f"24h Error Rate ({err_rate:.1%}) exceeded limit "
                        f"({settings.DIGEST_MAX_ERROR_RATE:.1%}) across {len(events_24h)} queries."
                    ),
                })

        avg_faith = _avg([m.get("faithfulness") for m in ragas_24h])
        if avg_faith is not None and avg_faith < settings.DIGEST_MIN_FAITHFULNESS:
            alerts.append({
                "metric": "faithfulness",
                "actual": avg_faith,
                "threshold": settings.DIGEST_MIN_FAITHFULNESS,
                "message": (
                    f"24h Faithfulness ({avg_faith:.1%}) fell below limit "
                    f"({settings.DIGEST_MIN_FAITHFULNESS:.1%}) across {len(ragas_24h)} RAGAS sample(s)."
                ),
            })

        delivery = send_threshold_alert(alerts, window_label=f"24h ending {day_key} UTC")
        _update_job_run(supabase, job_run_id, {
            "status": "completed",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "details": {"alerts": alerts, "delivery": delivery},
        })
        return {
            "status": "completed",
            "already_ran": False,
            "run_key": day_key,
            "job_run_id": job_run_id,
            "alerts": alerts,
            "delivery": delivery,
        }
    except Exception as e:
        err_msg = f"{type(e).__name__}: {str(e)[:450]}"
        logger.error(f"[DigestJob] Daily threshold alert failed for {day_key}: {err_msg}", exc_info=True)
        _update_job_run(supabase, job_run_id, {
            "status": "failed",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "error": err_msg,
        })
        return {
            "status": "failed",
            "already_ran": False,
            "run_key": day_key,
            "job_run_id": job_run_id,
            "error": err_msg,
        }
