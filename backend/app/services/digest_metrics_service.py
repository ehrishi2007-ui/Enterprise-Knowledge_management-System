"""Weekly digest metrics aggregation (pure Python/SQL, zero LLM calls).

Computes all 7 quantitative/operational sections for the last 7 days
compared against the previous 7 days:
  - adoption
  - knowledge_gaps
  - quality (with threshold flags)
  - efficiency (cache, latency, time-saved assumption)
  - document_health (most/least retrieved, 90d stale, OCR/parse failures)
  - security (401/403 + document lifecycle events with actor)
  - daily_trends (14 rolling 24h buckets for trend charts)
"""

import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from app.config import settings
from app.services.cache_service import normalize_question

logger = logging.getLogger(__name__)

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_GAP_ACTIONS = {
    "no_sources": "Upload or tag documentation covering this topic.",
    "low_confidence": "Review existing documents for gaps or unclear phrasing on this topic.",
    "no_relevant_chunks": "Add clearer terminology/headings or upload targeted docs for this query.",
    "low_precision": "Review chunking or document metadata/tags to improve retrieval precision.",
    "thumbs_down": "Review the assistant response and comments, then update or clarify the source document.",
}


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _in_window(ts: Optional[str], start: datetime, end: datetime) -> bool:
    dt = _parse_iso(ts)
    return dt is not None and start <= dt < end


def _safe_fetch(fn: Callable[[], Any], label: str) -> List[Dict[str, Any]]:
    """Run a Supabase query fail-soft so missing optional tables never crash aggregation."""
    try:
        resp = fn()
        return list(resp.data or [])
    except Exception as e:
        logger.warning(f"[DigestMetrics] Failed fetching {label}: {e}")
        return []


def _avg(values: Iterable[Optional[float]], digits: int = 4) -> Optional[float]:
    nums = [float(v) for v in values if v is not None]
    return round(sum(nums) / len(nums), digits) if nums else None


def _p95(values: Iterable[Optional[float]]) -> Optional[float]:
    nums = sorted(float(v) for v in values if v is not None)
    if not nums:
        return None
    idx = int(len(nums) * 0.95)
    return round(nums[min(idx, len(nums) - 1)], 2)


def _wow(current: Optional[float], previous: Optional[float], digits: int = 4) -> Dict[str, Any]:
    """Build a week-over-week comparison dict safely handling None and zero."""
    if current is None or previous is None:
        return {"current": current, "previous": previous, "delta": None, "pct_change": None}
    if isinstance(current, int) and isinstance(previous, int):
        delta: Any = current - previous
    else:
        delta = round(float(current) - float(previous), digits)
    if previous == 0:
        pct_change = 0.0 if current == 0 else None
    else:
        pct_change = round(((float(current) - float(previous)) / abs(float(previous))) * 100.0, 2)
    return {
        "current": current,
        "previous": previous,
        "delta": delta,
        "pct_change": pct_change,
    }


def _suggest_gap_action(reason: str) -> str:
    return _GAP_ACTIONS.get(reason, _GAP_ACTIONS["low_confidence"])


def _parse_sources(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, dict)]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [s for s in parsed if isinstance(s, dict)]
        except Exception:
            return []
    return []


def _unify_query_events(
    query_events: List[Dict[str, Any]],
    metrics_rows: List[Dict[str, Any]],
    profiles_by_id: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Combine `query_events` with legacy `metrics_log` rows without double-counting."""
    unified = list(query_events)
    seen_msg_ids = {str(e["message_id"]) for e in query_events if e.get("message_id")}
    events_empty = len(query_events) == 0

    for row in metrics_rows:
        msg_id = row.get("message_id")
        if msg_id is not None and str(msg_id) in seen_msg_ids:
            continue
        if msg_id is None and not events_empty:
            continue
        uid = str(row["user_id"]) if row.get("user_id") else None
        profile = profiles_by_id.get(uid or "", {})
        chunk_count = int(row.get("retrieved_chunk_count") or 0)
        hit = bool(row.get("hit_at_k"))
        unified.append({
            "message_id": str(msg_id) if msg_id is not None else None,
            "user_id": uid,
            "user_role": profile.get("role"),
            "user_department": profile.get("department"),
            "question": row.get("question") or "",
            "cache_hit": False,
            "latency_ms": int(row.get("response_time_ms") or 0),
            "had_error": bool(row.get("had_error")),
            "error_type": None,
            "source_count": chunk_count,
            "low_confidence": (not hit) or chunk_count == 0,
            "created_at": row.get("created_at"),
            "_from_metrics_fallback": True,
        })
    return unified


def _compute_adoption(cur_events: List[Dict[str, Any]], prev_events: List[Dict[str, Any]]) -> Dict[str, Any]:
    cur_users = {str(e["user_id"]) for e in cur_events if e.get("user_id")}
    prev_users = {str(e["user_id"]) for e in prev_events if e.get("user_id")}

    day_counts: Counter = Counter()
    hour_counts: Counter = Counter()
    role_counts: Counter = Counter()
    dept_counts: Counter = Counter()

    for ev in cur_events:
        dt = _parse_iso(ev.get("created_at"))
        if dt is not None:
            day_counts[dt.weekday()] += 1
            hour_counts[dt.hour] += 1
        role_counts[ev.get("user_role") or "Unknown"] += 1
        dept_counts[ev.get("user_department") or "Unknown"] += 1

    busiest_days = [
        {"day": _WEEKDAYS[wd], "count": count}
        for wd, count in sorted(day_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    busiest_hours = [
        {"hour_utc": hr, "label": f"{hr:02d}:00 UTC", "count": count}
        for hr, count in sorted(hour_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    ]
    usage_by_role = dict(sorted(role_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    usage_by_department = dict(sorted(dept_counts.items(), key=lambda kv: (-kv[1], kv[0])))

    return {
        "total_queries": _wow(len(cur_events), len(prev_events)),
        "active_users": _wow(len(cur_users), len(prev_users)),
        "busiest_days": busiest_days,
        "busiest_hours": busiest_hours,
        "usage_by_role": usage_by_role,
        "usage_by_department": usage_by_department,
    }


def _resolve_thumbs_down_question(
    msg_id: str,
    events_by_msg: Dict[str, Dict[str, Any]],
    metrics_by_msg: Dict[str, Dict[str, Any]],
    msgs_by_id: Dict[str, Dict[str, Any]],
    msgs_by_conv: Dict[str, List[Dict[str, Any]]],
) -> str:
    ev = events_by_msg.get(msg_id)
    if ev and ev.get("question"):
        return str(ev["question"])
    m = metrics_by_msg.get(msg_id)
    if m and m.get("question"):
        return str(m["question"])
    assistant_msg = msgs_by_id.get(msg_id)
    if assistant_msg:
        conv_id = str(assistant_msg.get("conversation_id") or "")
        assistant_dt = _parse_iso(assistant_msg.get("created_at"))
        candidates = []
        for cm in msgs_by_conv.get(conv_id, []):
            if cm.get("role") != "user":
                continue
            cm_dt = _parse_iso(cm.get("created_at"))
            if assistant_dt is None or (cm_dt is not None and cm_dt <= assistant_dt):
                candidates.append((cm_dt or datetime.min.replace(tzinfo=timezone.utc), cm.get("content") or ""))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            text = candidates[-1][1].strip()
            if text:
                return text
    return "(Question unavailable)"


def _compute_knowledge_gaps(
    cur_events: List[Dict[str, Any]],
    cur_metrics: List[Dict[str, Any]],
    cur_feedback: List[Dict[str, Any]],
    events_by_msg: Dict[str, Dict[str, Any]],
    metrics_by_msg: Dict[str, Dict[str, Any]],
    msgs_by_id: Dict[str, Dict[str, Any]],
    msgs_by_conv: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    # 1. Unanswered / low-confidence / low-retrieval queries (deduplicated by message_id)
    gap_groups: Dict[str, Dict[str, Any]] = {}
    seen_msg_ids = set()

    def _record_gap(question_raw: Optional[str], reason: str, msg_id: Optional[str]) -> None:
        if msg_id:
            if msg_id in seen_msg_ids:
                return
            seen_msg_ids.add(msg_id)
        norm = normalize_question(question_raw)
        if not norm:
            return
        display = (question_raw or "").strip()[:200]
        entry = gap_groups.setdefault(norm, {
            "question": display,
            "count": 0,
            "reasons": Counter(),
        })
        entry["count"] += 1
        entry["reasons"][reason] += 1

    for ev in cur_events:
        if ev.get("had_error") or ev.get("_from_metrics_fallback"):
            continue
        source_count = int(ev.get("source_count") or 0)
        if ev.get("low_confidence") or source_count == 0:
            reason = "no_sources" if source_count == 0 else "low_confidence"
            mid = str(ev["message_id"]) if ev.get("message_id") else None
            _record_gap(ev.get("question"), reason, mid)

    for m in cur_metrics:
        if m.get("had_error"):
            continue
        hit = m.get("hit_at_k")
        p_at_k = m.get("precision_at_k")
        is_low_ret = (hit is False) or (p_at_k is not None and float(p_at_k) < 0.3)
        if not is_low_ret:
            continue
        reason = "no_relevant_chunks" if hit is False else "low_precision"
        mid = str(m["message_id"]) if m.get("message_id") else None
        _record_gap(m.get("question"), reason, mid)

    unanswered_list = []
    for entry in sorted(gap_groups.values(), key=lambda g: (-g["count"], g["question"]))[:10]:
        top_reason = entry["reasons"].most_common(1)[0][0]
        unanswered_list.append({
            "question": entry["question"],
            "count": entry["count"],
            "reason": top_reason,
            "suggested_action": _suggest_gap_action(top_reason),
        })

    # 2. Thumbs-down feedback grouped by normalized question (privacy: no user IDs)
    td_groups: Dict[str, Dict[str, Any]] = {}
    for fb in cur_feedback:
        if fb.get("rating") != "not_helpful":
            continue
        msg_id = str(fb.get("message_id") or "")
        q_text = _resolve_thumbs_down_question(msg_id, events_by_msg, metrics_by_msg, msgs_by_id, msgs_by_conv)
        norm = normalize_question(q_text)
        if not norm:
            continue
        group = td_groups.setdefault(norm, {
            "question": q_text.strip()[:200],
            "count": 0,
            "comments": [],
        })
        group["count"] += 1
        comment = (fb.get("comment") or "").strip()
        if comment and comment not in group["comments"] and len(group["comments"]) < 3:
            group["comments"].append(comment[:200])

    thumbs_down_list = [
        {
            "question": g["question"],
            "count": g["count"],
            "comments": g["comments"],
            "suggested_action": _suggest_gap_action("thumbs_down"),
        }
        for g in sorted(td_groups.values(), key=lambda g: (-g["count"], g["question"]))[:10]
    ]

    return {
        "unanswered_or_low_confidence": unanswered_list,
        "thumbs_down_questions": thumbs_down_list,
    }


def _compute_quality(
    cur_events: List[Dict[str, Any]],
    prev_events: List[Dict[str, Any]],
    cur_metrics: List[Dict[str, Any]],
    prev_metrics: List[Dict[str, Any]],
    thresholds: Dict[str, float],
) -> Dict[str, Any]:
    cur_ragas = [m for m in cur_metrics if m.get("ragas_status") == "done"]
    prev_ragas = [m for m in prev_metrics if m.get("ragas_status") == "done"]

    cur_faith = _avg([m.get("faithfulness") for m in cur_ragas])
    prev_faith = _avg([m.get("faithfulness") for m in prev_ragas])
    cur_pak = _avg([m.get("precision_at_k") for m in cur_metrics])
    prev_pak = _avg([m.get("precision_at_k") for m in prev_metrics])
    cur_rak = _avg([m.get("recall_at_k") for m in cur_metrics])
    prev_rak = _avg([m.get("recall_at_k") for m in prev_metrics])
    cur_mrr = _avg([m.get("mrr") for m in cur_metrics])
    prev_mrr = _avg([m.get("mrr") for m in prev_metrics])

    cur_hit_rate = (
        round(sum(1 for m in cur_metrics if m.get("hit_at_k")) / len(cur_metrics), 4)
        if cur_metrics else None
    )
    prev_hit_rate = (
        round(sum(1 for m in prev_metrics if m.get("hit_at_k")) / len(prev_metrics), 4)
        if prev_metrics else None
    )

    ragas_coverage = round(len(cur_ragas) / len(cur_metrics), 4) if cur_metrics else None

    cur_err_rate = (
        round(sum(1 for e in cur_events if e.get("had_error")) / len(cur_events), 4)
        if cur_events else None
    )
    prev_err_rate = (
        round(sum(1 for e in prev_events if e.get("had_error")) / len(prev_events), 4)
        if prev_events else None
    )

    cur_ok = [e for e in cur_events if not e.get("had_error")]
    prev_ok = [e for e in prev_events if not e.get("had_error")]
    cur_cit_rate = (
        round(sum(1 for e in cur_ok if (e.get("source_count") or 0) > 0) / len(cur_ok), 4)
        if cur_ok else None
    )
    prev_cit_rate = (
        round(sum(1 for e in prev_ok if (e.get("source_count") or 0) > 0) / len(prev_ok), 4)
        if prev_ok else None
    )

    flags: List[Dict[str, Any]] = []
    checks = [
        (
            "faithfulness",
            "Faithfulness",
            cur_faith,
            thresholds["min_faithfulness"],
            "below",
            lambda a, t: a < t,
        ),
        (
            "precision_at_k",
            "Precision@K",
            cur_pak,
            thresholds["min_precision_at_k"],
            "below",
            lambda a, t: a < t,
        ),
        (
            "error_rate",
            "Error Rate",
            cur_err_rate,
            thresholds["max_error_rate"],
            "above",
            lambda a, t: a > t,
        ),
        (
            "citation_rate",
            "Citation Share",
            cur_cit_rate,
            thresholds["min_citation_rate"],
            "below",
            lambda a, t: a < t,
        ),
    ]
    for metric_key, label, actual, limit, direction, violated in checks:
        if actual is not None and violated(actual, limit):
            op = "<" if direction == "below" else ">"
            flags.append({
                "metric": metric_key,
                "label": label,
                "actual": actual,
                "threshold": limit,
                "direction": direction,
                "message": f"{label} ({actual:.1%}) is {direction} threshold ({op} {limit:.1%}).",
            })

    return {
        "faithfulness": _wow(cur_faith, prev_faith),
        "precision_at_k": _wow(cur_pak, prev_pak),
        "recall_at_k": _wow(cur_rak, prev_rak),
        "mrr": _wow(cur_mrr, prev_mrr),
        "hit_at_k_rate": _wow(cur_hit_rate, prev_hit_rate),
        "ragas_coverage": ragas_coverage,
        "ragas_sample_count": len(cur_ragas),
        "error_rate": _wow(cur_err_rate, prev_err_rate),
        "citation_rate": _wow(cur_cit_rate, prev_cit_rate),
        "thresholds": dict(thresholds),
        "threshold_flags": flags,
    }


def _compute_efficiency(
    cur_events: List[Dict[str, Any]],
    prev_events: List[Dict[str, Any]],
    minutes_per_query: float,
) -> Dict[str, Any]:
    cur_hits = sum(1 for e in cur_events if e.get("cache_hit"))
    prev_hits = sum(1 for e in prev_events if e.get("cache_hit"))
    cur_misses = len(cur_events) - cur_hits
    prev_misses = len(prev_events) - prev_hits

    cur_hit_rate = round(cur_hits / len(cur_events), 4) if cur_events else None
    prev_hit_rate = round(prev_hits / len(prev_events), 4) if prev_events else None

    cur_lat = [e.get("latency_ms") for e in cur_events if e.get("latency_ms") is not None]
    prev_lat = [e.get("latency_ms") for e in prev_events if e.get("latency_ms") is not None]

    hit_lat = [e.get("latency_ms") for e in cur_events if e.get("cache_hit") and e.get("latency_ms") is not None]
    miss_lat = [e.get("latency_ms") for e in cur_events if not e.get("cache_hit") and e.get("latency_ms") is not None]

    answered_queries = sum(1 for e in cur_events if not e.get("had_error"))
    est_minutes = round(answered_queries * minutes_per_query, 1)
    est_hours = round(est_minutes / 60.0, 2)

    return {
        "cache_hits": _wow(cur_hits, prev_hits),
        "cache_misses": _wow(cur_misses, prev_misses),
        "cache_hit_rate": _wow(cur_hit_rate, prev_hit_rate),
        "llm_calls_avoided": _wow(cur_hits, prev_hits),
        "avg_latency_ms": _wow(_avg(cur_lat, digits=2), _avg(prev_lat, digits=2), digits=2),
        "p95_latency_ms": _wow(_p95(cur_lat), _p95(prev_lat), digits=2),
        "avg_cache_hit_latency_ms": _avg(hit_lat, digits=2),
        "avg_cache_miss_latency_ms": _avg(miss_lat, digits=2),
        "answered_queries": answered_queries,
        "minutes_saved_per_query": minutes_per_query,
        "estimated_minutes_saved": est_minutes,
        "estimated_hours_saved": est_hours,
        "time_saved_assumption": (
            f"Assumption: {minutes_per_query:g} min saved per answered query (MINUTES_SAVED_PER_QUERY)"
        ),
    }


def _compute_document_health(
    documents: List[Dict[str, Any]],
    assistant_msgs_90d: List[Dict[str, Any]],
    week_start: datetime,
    stale_cutoff: datetime,
    stale_days: int,
) -> Dict[str, Any]:
    cur_7d_retrievals: Counter = Counter()
    last_retrieved_at: Dict[str, datetime] = {}

    for msg in assistant_msgs_90d:
        msg_dt = _parse_iso(msg.get("created_at"))
        if msg_dt is None:
            continue
        cited_ids = {
            str(s["document_id"])
            for s in _parse_sources(msg.get("sources"))
            if s.get("document_id")
        }
        for doc_id in cited_ids:
            if msg_dt >= week_start:
                cur_7d_retrievals[doc_id] += 1
            prev_dt = last_retrieved_at.get(doc_id)
            if prev_dt is None or msg_dt > prev_dt:
                last_retrieved_at[doc_id] = msg_dt

    doc_rows = []
    failed_docs = []
    stale_docs = []

    for doc in documents:
        doc_id = str(doc.get("id") or "")
        title = doc.get("title") or doc.get("filename") or "Untitled"
        department = doc.get("department") or "General"
        status = doc.get("processing_status") or "unknown"
        chunk_count = int(doc.get("chunk_count") or 0)
        count_7d = int(cur_7d_retrievals.get(doc_id, 0))

        entry = {
            "id": doc_id,
            "title": title,
            "department": department,
            "retrieval_count": count_7d,
            "processing_status": status,
            "created_at": doc.get("created_at"),
        }
        doc_rows.append(entry)

        if status == "failed" or (status == "completed" and chunk_count == 0):
            failed_docs.append({
                "id": doc_id,
                "title": title,
                "filename": doc.get("filename") or "",
                "department": department,
                "processing_status": status,
                "chunk_count": chunk_count,
                "created_at": doc.get("created_at"),
            })

        last_updated = _parse_iso(doc.get("updated_at") or doc.get("created_at"))
        last_ret = last_retrieved_at.get(doc_id)
        if last_updated is not None and last_updated < stale_cutoff:
            if last_ret is None or last_ret < stale_cutoff:
                stale_docs.append({
                    "id": doc_id,
                    "title": title,
                    "department": department,
                    "last_updated_at": last_updated.isoformat(),
                    "last_retrieved_at": last_ret.isoformat() if last_ret else None,
                    "_sort_dt": last_updated,
                })

    most_retrieved = [
        {k: d[k] for k in ("id", "title", "department", "retrieval_count")}
        for d in sorted(doc_rows, key=lambda d: (-d["retrieval_count"], d["title"]))
        if d["retrieval_count"] > 0
    ][:5]

    completed_docs = [d for d in doc_rows if d["processing_status"] == "completed"]
    least_retrieved = [
        {k: d[k] for k in ("id", "title", "department", "retrieval_count")}
        for d in sorted(completed_docs, key=lambda d: (d["retrieval_count"], str(d["created_at"] or ""), d["title"]))
    ][:5]

    stale_sorted = sorted(stale_docs, key=lambda d: d["_sort_dt"])
    stale_trimmed = [
        {k: d[k] for k in ("id", "title", "department", "last_updated_at", "last_retrieved_at")}
        for d in stale_sorted[:20]
    ]

    return {
        "total_documents": len(documents),
        "most_retrieved": most_retrieved,
        "least_retrieved": least_retrieved,
        "stale_documents_90d": stale_trimmed,
        "stale_documents_count": len(stale_sorted),
        "stale_days_threshold": stale_days,
        "failed_documents": failed_docs,
    }


def _compute_security(
    cur_audit: List[Dict[str, Any]],
    prev_audit: List[Dict[str, Any]],
) -> Dict[str, Any]:
    def _count(rows: List[Dict[str, Any]], types: Tuple[str, ...]) -> int:
        return sum(1 for r in rows if r.get("event_type") in types)

    doc_types = ("document_upload", "document_update", "document_reprocess", "document_delete")
    recent_doc = sorted(
        [r for r in cur_audit if r.get("event_type") in doc_types],
        key=lambda r: str(r.get("created_at") or ""),
        reverse=True,
    )[:25]
    recent_denied = sorted(
        [r for r in cur_audit if r.get("event_type") == "access_denied"],
        key=lambda r: str(r.get("created_at") or ""),
        reverse=True,
    )[:15]

    return {
        "auth_rejected_count": _wow(_count(cur_audit, ("auth_rejected",)), _count(prev_audit, ("auth_rejected",))),
        "access_denied_count": _wow(_count(cur_audit, ("access_denied",)), _count(prev_audit, ("access_denied",))),
        "document_uploads_count": _wow(_count(cur_audit, ("document_upload",)), _count(prev_audit, ("document_upload",))),
        "document_updates_count": _wow(
            _count(cur_audit, ("document_update", "document_reprocess")),
            _count(prev_audit, ("document_update", "document_reprocess")),
        ),
        "document_deletes_count": _wow(_count(cur_audit, ("document_delete",)), _count(prev_audit, ("document_delete",))),
        "recent_document_activity": [
            {
                "event_type": r.get("event_type"),
                "actor_label": r.get("actor_label") or "Unknown",
                "actor_role": r.get("actor_role") or "unknown",
                "resource_id": r.get("resource_id"),
                "resource_name": r.get("resource_name"),
                "reason": r.get("reason"),
                "created_at": r.get("created_at"),
            }
            for r in recent_doc
        ],
        "recent_access_denied": [
            {
                "actor_label": r.get("actor_label") or "Unknown",
                "actor_role": r.get("actor_role") or "unknown",
                "resource_type": r.get("resource_type"),
                "resource_name": r.get("resource_name"),
                "reason": r.get("reason"),
                "created_at": r.get("created_at"),
            }
            for r in recent_denied
        ],
        "note": (
            "Tracks backend JWT rejections (HTTP 401), access-denied events (HTTP 403), "
            "and document lifecycle changes. Frontend Supabase sign-in failures are not visible to the backend."
        ),
    }


def _compute_daily_trends(
    all_events: List[Dict[str, Any]],
    all_metrics: List[Dict[str, Any]],
    prev_week_start: datetime,
) -> List[Dict[str, Any]]:
    event_buckets: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    metric_buckets: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

    def _bucket_idx(ts: Optional[str]) -> Optional[int]:
        dt = _parse_iso(ts)
        if dt is None:
            return None
        delta_sec = (dt - prev_week_start).total_seconds()
        if delta_sec < 0 or delta_sec >= 14 * 86400:
            return None
        return min(13, int(delta_sec // 86400))

    for ev in all_events:
        idx = _bucket_idx(ev.get("created_at"))
        if idx is not None:
            event_buckets[idx].append(ev)
    for m in all_metrics:
        idx = _bucket_idx(m.get("created_at"))
        if idx is not None:
            metric_buckets[idx].append(m)

    trends = []
    for idx in range(14):
        bucket_end = prev_week_start + timedelta(days=idx + 1)
        label_date = (bucket_end - timedelta(seconds=1)).date().isoformat()
        period = "previous" if idx < 7 else "current"

        evs = event_buckets[idx]
        mets = metric_buckets[idx]
        ragas = [m for m in mets if m.get("ragas_status") == "done"]

        q_count = len(evs)
        hits = sum(1 for e in evs if e.get("cache_hit"))
        errs = sum(1 for e in evs if e.get("had_error"))

        trends.append({
            "date": label_date,
            "period": period,
            "queries": q_count,
            "cache_hits": hits,
            "cache_hit_rate": round(hits / q_count, 4) if q_count else None,
            "avg_latency_ms": _avg([e.get("latency_ms") for e in evs], digits=2),
            "error_rate": round(errs / q_count, 4) if q_count else None,
            "avg_faithfulness": _avg([m.get("faithfulness") for m in ragas]),
            "avg_precision_at_k": _avg([m.get("precision_at_k") for m in mets]),
        })
    return trends


def find_latest_activity_time(supabase) -> Optional[datetime]:
    """Return the newest query timestamp across query_events, metrics_log, or chat_messages."""
    candidates: List[datetime] = []
    for table in ("query_events", "metrics_log", "chat_messages"):
        rows = _safe_fetch(
            lambda t=table: supabase.table(t).select("created_at").order("created_at", desc=True).limit(1).execute(),
            f"{table}_latest",
        )
        if rows:
            dt = _parse_iso(rows[0].get("created_at"))
            if dt is not None:
                candidates.append(dt)
    return max(candidates) if candidates else None


def compute_weekly_digest_metrics(
    supabase,
    *,
    reference_time: Optional[datetime] = None,
    minutes_saved_per_query: Optional[float] = None,
    thresholds: Optional[Dict[str, float]] = None,
    stale_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute all weekly digest metrics in plain Python/SQL over [ref-7d, ref) vs [ref-14d, ref-7d)."""
    ref = (reference_time or datetime.now(timezone.utc)).astimezone(timezone.utc)
    week_end = ref
    week_start = ref - timedelta(days=7)
    prev_week_start = ref - timedelta(days=14)

    stale_days_val = int(stale_days if stale_days is not None else settings.DIGEST_STALE_DOCUMENT_DAYS)
    stale_cutoff = ref - timedelta(days=stale_days_val)
    minutes_val = float(
        minutes_saved_per_query if minutes_saved_per_query is not None else settings.MINUTES_SAVED_PER_QUERY
    )

    eff_thresholds = {
        "min_faithfulness": settings.DIGEST_MIN_FAITHFULNESS,
        "min_precision_at_k": settings.DIGEST_MIN_PRECISION_AT_K,
        "max_error_rate": settings.DIGEST_MAX_ERROR_RATE,
        "min_citation_rate": settings.DIGEST_MIN_CITATION_RATE,
    }
    if thresholds:
        eff_thresholds.update(thresholds)

    iso_year, iso_week, _ = ref.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    # Pad query lower bound by 1 day so ISO string formatting differences ('Z' vs '+00:00')
    # never drop boundary rows before Python's exact [start, end) datetime filter runs.
    fetch_14d_since = (prev_week_start - timedelta(days=1)).isoformat()
    fetch_msg_since = (min(prev_week_start, stale_cutoff) - timedelta(days=1)).isoformat()

    raw_events = _safe_fetch(
        lambda: supabase.table("query_events").select("*").gte("created_at", fetch_14d_since).execute(),
        "query_events",
    )
    raw_metrics = _safe_fetch(
        lambda: supabase.table("metrics_log").select("*").gte("created_at", fetch_14d_since).execute(),
        "metrics_log",
    )
    raw_feedback = _safe_fetch(
        lambda: supabase.table("feedback").select("*").gte("created_at", (week_start - timedelta(days=1)).isoformat()).execute(),
        "feedback",
    )
    raw_profiles = _safe_fetch(
        lambda: supabase.table("profiles").select("id, role, department").execute(),
        "profiles",
    )
    raw_documents = _safe_fetch(
        lambda: supabase.table("documents").select("*").execute(),
        "documents",
    )
    raw_messages = _safe_fetch(
        lambda: supabase.table("chat_messages").select("id, conversation_id, role, content, sources, created_at").gte("created_at", fetch_msg_since).execute(),
        "chat_messages",
    )
    raw_audit = _safe_fetch(
        lambda: supabase.table("audit_events").select("*").gte("created_at", fetch_14d_since).execute(),
        "audit_events",
    )

    events_14d = [r for r in raw_events if _in_window(r.get("created_at"), prev_week_start, week_end)]
    metrics_14d = [r for r in raw_metrics if _in_window(r.get("created_at"), prev_week_start, week_end)]
    cur_feedback = [r for r in raw_feedback if _in_window(r.get("created_at"), week_start, week_end)]
    audit_14d = [r for r in raw_audit if _in_window(r.get("created_at"), prev_week_start, week_end)]

    profiles_by_id = {str(p["id"]): p for p in raw_profiles if p.get("id")}
    unified_14d = _unify_query_events(events_14d, metrics_14d, profiles_by_id)

    cur_events = [e for e in unified_14d if _in_window(e.get("created_at"), week_start, week_end)]
    prev_events = [e for e in unified_14d if _in_window(e.get("created_at"), prev_week_start, week_start)]

    cur_metrics = [m for m in metrics_14d if _in_window(m.get("created_at"), week_start, week_end)]
    prev_metrics = [m for m in metrics_14d if _in_window(m.get("created_at"), prev_week_start, week_start)]

    cur_audit = [a for a in audit_14d if _in_window(a.get("created_at"), week_start, week_end)]
    prev_audit = [a for a in audit_14d if _in_window(a.get("created_at"), prev_week_start, week_start)]

    events_by_msg = {str(e["message_id"]): e for e in cur_events if e.get("message_id")}
    metrics_by_msg = {str(m["message_id"]): m for m in cur_metrics if m.get("message_id")}
    msgs_by_id: Dict[str, Dict[str, Any]] = {}
    msgs_by_conv: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    assistant_msgs_90d: List[Dict[str, Any]] = []

    for msg in raw_messages:
        if msg.get("id"):
            msgs_by_id[str(msg["id"])] = msg
        if msg.get("conversation_id"):
            msgs_by_conv[str(msg["conversation_id"])].append(msg)
        if msg.get("role") == "assistant" and _in_window(msg.get("created_at"), stale_cutoff, week_end):
            assistant_msgs_90d.append(msg)

    return {
        "period": {
            "week_key": week_key,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "prev_week_start": prev_week_start.isoformat(),
            "prev_week_end": week_start.isoformat(),
            "label": f"{week_start.strftime('%Y-%m-%d')} to {week_end.strftime('%Y-%m-%d')} ({week_key})",
        },
        "adoption": _compute_adoption(cur_events, prev_events),
        "knowledge_gaps": _compute_knowledge_gaps(
            cur_events, cur_metrics, cur_feedback,
            events_by_msg, metrics_by_msg, msgs_by_id, msgs_by_conv,
        ),
        "quality": _compute_quality(cur_events, prev_events, cur_metrics, prev_metrics, eff_thresholds),
        "efficiency": _compute_efficiency(cur_events, prev_events, minutes_val),
        "document_health": _compute_document_health(
            raw_documents, assistant_msgs_90d, week_start, stale_cutoff, stale_days_val,
        ),
        "security": _compute_security(cur_audit, prev_audit),
        "daily_trends": _compute_daily_trends(unified_14d, metrics_14d, prev_week_start),
    }
