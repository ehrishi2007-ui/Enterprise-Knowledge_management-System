"""APScheduler lifecycle management inside the FastAPI process."""

import logging
from typing import Any, Dict, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import settings
from app.dependencies import get_supabase_client
from app.services.digest_job_service import run_daily_threshold_alert, run_weekly_digest_job

logger = logging.getLogger(__name__)

_scheduler: Optional[BackgroundScheduler] = None


def parse_cron_expression(expr: str) -> Dict[str, str]:
    """Parse a standard 5-field cron string into APScheduler CronTrigger kwargs."""
    parts = (expr or "").strip().split()
    if len(parts) != 5:
        raise ValueError(
            f"Expected 5-field cron expression (minute hour day month day_of_week), got: {expr!r}"
        )
    minute, hour, day, month, day_of_week = parts
    return {
        "minute": minute,
        "hour": hour,
        "day": day,
        "month": month,
        "day_of_week": day_of_week,
    }


def _scheduled_weekly_digest() -> None:
    supabase = get_supabase_client()
    run_weekly_digest_job(supabase, trigger="scheduled")


def _scheduled_daily_alert() -> None:
    supabase = get_supabase_client()
    run_daily_threshold_alert(supabase, trigger="scheduled")


def start_scheduler() -> bool:
    """Start APScheduler with weekly digest and optional daily alert jobs."""
    global _scheduler
    if not settings.SCHEDULER_ENABLED:
        logger.info("[Scheduler] Disabled via SCHEDULER_ENABLED=false.")
        return False
    if _scheduler is not None and _scheduler.running:
        return True

    tz = settings.SCHEDULER_TIMEZONE or "UTC"
    scheduler = BackgroundScheduler(timezone=tz)

    weekly_cron = parse_cron_expression(settings.WEEKLY_DIGEST_CRON)
    scheduler.add_job(
        _scheduled_weekly_digest,
        trigger=CronTrigger(**weekly_cron, timezone=tz),
        id="weekly_digest",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    if settings.DAILY_ALERT_ENABLED:
        daily_cron = parse_cron_expression(settings.DAILY_ALERT_CRON)
        scheduler.add_job(
            _scheduled_daily_alert,
            trigger=CronTrigger(**daily_cron, timezone=tz),
            id="daily_threshold_alert",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

    scheduler.start()
    _scheduler = scheduler
    logger.info(
        f"[Scheduler] Started (tz={tz}, weekly='{settings.WEEKLY_DIGEST_CRON}', "
        f"daily_alert={settings.DAILY_ALERT_ENABLED})"
    )
    return True


def stop_scheduler() -> None:
    """Shut down APScheduler cleanly if running."""
    global _scheduler
    if _scheduler is not None:
        try:
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
        except Exception as e:
            logger.warning(f"[Scheduler] Shutdown warning: {e}")
        finally:
            _scheduler = None


def get_scheduler_status() -> Dict[str, Any]:
    """Return live scheduler state and next scheduled run times."""
    running = bool(_scheduler is not None and _scheduler.running)
    jobs = []
    if _scheduler is not None:
        for job in _scheduler.get_jobs():
            jobs.append({
                "id": job.id,
                "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
            })
    return {
        "enabled": bool(settings.SCHEDULER_ENABLED),
        "running": running,
        "timezone": settings.SCHEDULER_TIMEZONE,
        "weekly_cron": settings.WEEKLY_DIGEST_CRON,
        "daily_alert_enabled": bool(settings.DAILY_ALERT_ENABLED),
        "daily_alert_cron": settings.DAILY_ALERT_CRON,
        "jobs": jobs,
    }
