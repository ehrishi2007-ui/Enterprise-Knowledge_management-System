"""Answer cache backed by the Supabase `query_cache` table.

Safety model
------------
The cache key is a hash of (key version, access scope, normalized question).
The access scope contains every input the RAG pipeline uses for RBAC
filtering (role, the user's own department, the optional department filter),
so a cached answer is only ever served to users who would have retrieved
exactly the same set of permitted documents.

Admins bypass RBAC in the pipeline, so all admins share one scope.

Entries are invalidated when any document they cite is updated or deleted,
and expire after CACHE_TTL_HOURS. All database errors fail open (treated
as a cache miss) so the cache can never break /ask.
"""

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

from app.config import settings

logger = logging.getLogger(__name__)

TABLE = "query_cache"
CACHE_KEY_VERSION = "v1"
_WHITESPACE = re.compile(r"\s+")

# Phrases the system prompt uses when the context is insufficient.
_LOW_CONFIDENCE_MARKERS = (
    "don't have enough information",
    "do not have enough information",
    "not enough information",
)


# ── Pure helpers ────────────────────────────────────────────────────────────

def normalize_question(question: Optional[str]) -> str:
    """Lowercase, trim and collapse internal whitespace."""
    return _WHITESPACE.sub(" ", (question or "").strip().lower())


def build_scope(role: Optional[str], department: Optional[str], department_filter: Optional[str] = None) -> str:
    """Describe the user's document-access scope as a stable string."""
    role_n = (role or "employee").strip().lower()
    if role_n == "admin":
        return "role=admin"
    dept_n = (department or "").strip().lower()
    filter_n = (department_filter or "all").strip().lower()
    return f"role={role_n}|dept={dept_n}|filter={filter_n}"


def make_cache_key(question: str, scope: str) -> str:
    raw = f"{CACHE_KEY_VERSION}|{scope}|{normalize_question(question)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def extract_source_document_ids(sources: Iterable[Dict[str, Any]]) -> List[str]:
    ids = {str(s.get("document_id")) for s in (sources or []) if s and s.get("document_id")}
    return sorted(ids)


def is_low_confidence(answer: Optional[str], sources: Optional[list]) -> bool:
    if not sources:
        return True
    text = (answer or "").lower()
    return any(marker in text for marker in _LOW_CONFIDENCE_MARKERS)


def should_cache(answer: Optional[str], sources: Optional[list], had_error: bool, has_history: bool) -> bool:
    """Only cache standalone, successful, grounded answers.

    - Follow-up questions depend on conversation history, so never cache them.
    - Answers without citations are not cached: they cannot be invalidated by
      document changes and would hide newly uploaded documents.
    """
    if had_error or has_history or not answer:
        return False
    if not extract_source_document_ids(sources or []):
        return False
    return not is_low_confidence(answer, sources)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── Cache store ─────────────────────────────────────────────────────────────

class QueryCache:
    def __init__(
        self,
        ttl_hours: Optional[float] = None,
        enabled: Optional[bool] = None,
        now_fn: Callable[[], datetime] = _utcnow,
    ):
        self._ttl_hours = ttl_hours
        self._enabled = enabled
        self._now = now_fn

    @property
    def ttl_hours(self) -> float:
        return float(self._ttl_hours if self._ttl_hours is not None else settings.CACHE_TTL_HOURS)

    @property
    def enabled(self) -> bool:
        return bool(self._enabled if self._enabled is not None else settings.CACHE_ENABLED)

    def get(self, supabase, key: str) -> Optional[Dict[str, Any]]:
        """Return a non-expired entry and bump its hit counter, else None."""
        if not self.enabled:
            return None
        now_iso = self._now().isoformat()
        try:
            resp = (
                supabase.table(TABLE).select("*")
                .eq("cache_key", key)
                .gt("expires_at", now_iso)
                .limit(1)
                .execute()
            )
            if not resp.data:
                return None
            row = resp.data[0]
        except Exception as e:
            logger.warning(f"[Cache] lookup failed, treating as miss: {e}")
            return None

        try:
            # Non-atomic increment is acceptable: hit_count is informational only.
            supabase.table(TABLE).update({
                "hit_count": int(row.get("hit_count") or 0) + 1,
                "last_hit_at": now_iso,
            }).eq("cache_key", key).execute()
        except Exception as e:
            logger.warning(f"[Cache] failed to update hit_count: {e}")
        return row

    def set(self, supabase, key: str, question: str, scope: str, answer: str, sources: list) -> bool:
        if not self.enabled:
            return False
        now = self._now()
        row = {
            "cache_key": key,
            "normalized_question": normalize_question(question)[:1000],
            "scope": scope,
            "answer": answer,
            "citations": sources or [],
            "source_document_ids": extract_source_document_ids(sources),
            "hit_count": 0,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(hours=self.ttl_hours)).isoformat(),
            "last_hit_at": None,
        }
        try:
            supabase.table(TABLE).upsert(row, on_conflict="cache_key").execute()
            return True
        except Exception as e:
            logger.warning(f"[Cache] failed to store entry: {e}")
            return False

    def invalidate_document(self, supabase, document_id: str) -> int:
        """Delete every cached answer that cites `document_id`. Returns rows removed."""
        try:
            resp = supabase.table(TABLE).delete().contains("source_document_ids", [str(document_id)]).execute()
            removed = len(resp.data or [])
            if removed:
                logger.info(f"[Cache] invalidated {removed} entries citing document {document_id}")
            return removed
        except Exception as e:
            logger.warning(f"[Cache] invalidation failed for document {document_id}: {e}")
            return 0

    def purge_expired(self, supabase) -> int:
        try:
            resp = supabase.table(TABLE).delete().lt("expires_at", self._now().isoformat()).execute()
            return len(resp.data or [])
        except Exception as e:
            logger.warning(f"[Cache] purge failed: {e}")
            return 0


query_cache = QueryCache()
