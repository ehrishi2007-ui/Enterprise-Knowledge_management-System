"""Security and document lifecycle audit logging (`audit_events` table).

Never raises and never logs JWTs, passwords, or raw secret values.
"""

import logging
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

TABLE = "audit_events"


def actor_fields(user: Optional[dict]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract (actor_id, actor_role, actor_label) from a user dict."""
    if not user:
        return None, None, None
    actor_id = str(user["id"]) if user.get("id") else None
    actor_role = user.get("role")
    actor_label = user.get("display_name") or user.get("email")
    return actor_id, actor_role, actor_label


def log_audit_event(
    supabase,
    *,
    event_type: str,
    actor_id: Optional[str] = None,
    actor_role: Optional[str] = None,
    actor_label: Optional[str] = None,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    resource_name: Optional[str] = None,
    reason: Optional[str] = None,
) -> None:
    """Insert an audit_events row; swallow errors so requests never fail."""
    if supabase is None:
        return
    row = {
        "event_type": event_type,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "actor_label": actor_label[:200] if actor_label else None,
        "resource_type": resource_type,
        "resource_id": str(resource_id) if resource_id is not None else None,
        "resource_name": resource_name[:250] if resource_name else None,
        "reason": reason[:200] if reason else None,
    }
    try:
        supabase.table(TABLE).insert(row).execute()
    except Exception as e:
        logger.warning(f"[Audit] failed to log {event_type}: {e}")
