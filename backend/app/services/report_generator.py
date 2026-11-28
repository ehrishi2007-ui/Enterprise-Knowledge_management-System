"""Weekly digest report generator: Gemini executive summary, matplotlib charts,
self-contained HTML, and ReportLab PDF, plus disk & Supabase persistence.
"""

import base64
import html
import io
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    HRFlowable,
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.config import settings
from app.services.report_delivery_service import send_report_email, send_webhook_notification

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


# ── Formatting helpers ──────────────────────────────────────────────────────

def _fmt_int(val: Any) -> str:
    if val is None:
        return "N/A"
    return f"{int(val):,}"


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val) * 100:.1f}%"


def _fmt_ms(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):,.0f} ms"


def _fmt_wow_delta(wow: Optional[Dict[str, Any]], *, kind: str = "int") -> str:
    if not wow:
        return "N/A"
    cur = wow.get("current")
    prev = wow.get("previous")
    pct = wow.get("pct_change")
    if cur is None:
        return "N/A"
    if kind == "pct":
        cur_s = _fmt_pct(cur)
        prev_s = _fmt_pct(prev)
    elif kind == "ms":
        cur_s = _fmt_ms(cur)
        prev_s = _fmt_ms(prev)
    else:
        cur_s = _fmt_int(cur)
        prev_s = _fmt_int(prev)
    if prev is None:
        return f"{cur_s} (prev: N/A)"
    pct_s = f", {pct:+.1f}%" if pct is not None else ""
    return f"{cur_s} (prev: {prev_s}{pct_s})"


def _short_date(date_str: str) -> str:
    return date_str[5:10] if len(date_str) >= 10 else date_str


# ── 1. Executive Summary (Gemini + Deterministic Fallback) ──────────────────

def _compact_metrics_for_llm(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Extract only computed aggregates (never user IDs or PII) for Gemini prompting."""
    adoption = metrics.get("adoption", {})
    quality = metrics.get("quality", {})
    efficiency = metrics.get("efficiency", {})
    gaps = metrics.get("knowledge_gaps", {})
    doc_health = metrics.get("document_health", {})
    security = metrics.get("security", {})

    return {
        "period": metrics.get("period", {}),
        "adoption": {
            "total_queries": adoption.get("total_queries"),
            "active_users": adoption.get("active_users"),
            "usage_by_role": adoption.get("usage_by_role"),
            "usage_by_department": adoption.get("usage_by_department"),
        },
        "quality": {
            "faithfulness": quality.get("faithfulness"),
            "precision_at_k": quality.get("precision_at_k"),
            "error_rate": quality.get("error_rate"),
            "citation_rate": quality.get("citation_rate"),
            "threshold_flags": [f.get("message") for f in (quality.get("threshold_flags") or [])],
        },
        "efficiency": {
            "cache_hit_rate": efficiency.get("cache_hit_rate"),
            "llm_calls_avoided": efficiency.get("llm_calls_avoided"),
            "avg_latency_ms": efficiency.get("avg_latency_ms"),
            "p95_latency_ms": efficiency.get("p95_latency_ms"),
            "estimated_minutes_saved": efficiency.get("estimated_minutes_saved"),
            "time_saved_assumption": efficiency.get("time_saved_assumption"),
        },
        "knowledge_gaps": {
            "top_unanswered": [
                {"question": g.get("question"), "count": g.get("count"), "reason": g.get("reason")}
                for g in (gaps.get("unanswered_or_low_confidence") or [])[:3]
            ],
            "top_thumbs_down": [
                {"question": g.get("question"), "count": g.get("count")}
                for g in (gaps.get("thumbs_down_questions") or [])[:3]
            ],
        },
        "document_health": {
            "total_documents": doc_health.get("total_documents"),
            "stale_documents_count": doc_health.get("stale_documents_count"),
            "failed_documents_count": len(doc_health.get("failed_documents") or []),
        },
        "security": {
            "auth_rejected_count": security.get("auth_rejected_count"),
            "access_denied_count": security.get("access_denied_count"),
            "document_uploads_count": security.get("document_uploads_count"),
            "document_deletes_count": security.get("document_deletes_count"),
        },
    }


def _build_fallback_summary(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic 3-4 sentence summary + 2-3 recommendations strictly from computed metrics."""
    adoption = metrics.get("adoption", {})
    quality = metrics.get("quality", {})
    efficiency = metrics.get("efficiency", {})
    gaps = metrics.get("knowledge_gaps", {})
    doc_health = metrics.get("document_health", {})

    q_total = (adoption.get("total_queries") or {}).get("current") or 0
    q_prev = (adoption.get("total_queries") or {}).get("previous") or 0
    q_pct = (adoption.get("total_queries") or {}).get("pct_change")
    users_cur = (adoption.get("active_users") or {}).get("current") or 0
    pct_txt = f" ({q_pct:+.1f}% vs last week)" if q_pct is not None and q_prev > 0 else ""

    hit_rate = (efficiency.get("cache_hit_rate") or {}).get("current")
    avoided = (efficiency.get("llm_calls_avoided") or {}).get("current") or 0
    avg_lat = (efficiency.get("avg_latency_ms") or {}).get("current")
    est_min = efficiency.get("estimated_minutes_saved") or 0.0

    faith = (quality.get("faithfulness") or {}).get("current")
    pak = (quality.get("precision_at_k") or {}).get("current")
    err_rate = (quality.get("error_rate") or {}).get("current")
    flags = quality.get("threshold_flags") or []

    sentences = [
        f"During this reporting week, EKMS processed {q_total} queries across {users_cur} active users{pct_txt}.",
        f"Answer caching achieved a {_fmt_pct(hit_rate)} hit rate, avoiding {avoided} LLM calls with an average latency of {_fmt_ms(avg_lat)} and an estimated {est_min:.1f} minutes saved.",
        f"Answer quality measured {_fmt_pct(faith)} faithfulness, {_fmt_pct(pak)} Precision@K, and a {_fmt_pct(err_rate)} error rate across {len(flags)} threshold alert(s).",
    ]
    if flags:
        sentences.append(f"Action is required on quality alerts: {flags[0].get('message', '')}")

    recs: List[str] = []
    unanswered = gaps.get("unanswered_or_low_confidence") or []
    thumbs_down = gaps.get("thumbs_down_questions") or []
    if unanswered:
        recs.append(
            f"Address the top knowledge gap ('{unanswered[0].get('question', '')[:80]}', {unanswered[0].get('count', 0)}x) by uploading or updating relevant source documents."
        )
    if thumbs_down:
        recs.append(
            f"Review thumbs-down responses starting with '{thumbs_down[0].get('question', '')[:80]}' ({thumbs_down[0].get('count', 0)}x) and clarify underlying docs."
        )
    failed_cnt = len(doc_health.get("failed_documents") or [])
    stale_cnt = doc_health.get("stale_documents_count") or 0
    if failed_cnt > 0:
        recs.append(f"Reprocess or replace the {failed_cnt} document(s) with failed or zero-chunk OCR/parsing.")
    elif stale_cnt > 0:
        recs.append(f"Audit {stale_cnt} stale document(s) untouched and unretrieved for over {doc_health.get('stale_days_threshold', 90)} days.")
    for flag in flags:
        if len(recs) >= 3:
            break
        recs.append(f"Investigate {flag.get('label', 'metric')} threshold alert ({flag.get('message', '')}).")
    if len(recs) < 2:
        recs.append("Continue monitoring weekly cache hit rates and RAGAS faithfulness trends as document coverage expands.")
    if len(recs) < 2:
        recs.append("Encourage department leads to review unanswered queries and submit updated policy documents.")

    return {
        "summary": " ".join(sentences[:4]),
        "recommendations": recs[:3],
        "source": "fallback",
    }


def _parse_llm_summary_json(raw_text: str) -> Optional[Dict[str, Any]]:
    cleaned = _FENCE_RE.sub("", (raw_text or "").strip()).strip()
    if not cleaned:
        return None
    # Also handle leading prose before a JSON object if present
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        return None
    summary = str(data.get("summary") or "").strip()
    recs_raw = data.get("recommendations")
    if not summary or not isinstance(recs_raw, list):
        return None
    recs = [str(r).strip() for r in recs_raw if str(r).strip()][:3]
    if len(recs) < 2:
        return None
    return {"summary": summary, "recommendations": recs, "source": "gemini"}


def generate_executive_summary(
    metrics: Dict[str, Any],
    *,
    llm_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Generate 3-4 summary sentences + 2-3 recommendations using ONLY computed metrics."""
    compact = _compact_metrics_for_llm(metrics)
    prompt = (
        "You are an enterprise AI operations analyst writing the weekly executive summary for EKMS.\n"
        "Use ONLY the exact numbers present in the JSON metrics below. NEVER invent, estimate, or alter any number.\n"
        "Return ONLY valid JSON (no markdown fences) with this exact shape:\n"
        '{"summary": "<3 to 4 concise sentences>", "recommendations": ["<action 1>", "<action 2>"]}\n'
        "Provide 2 to 3 specific, actionable recommendations grounded in the computed metrics.\n\n"
        f"COMPUTED_METRICS_JSON:\n{json.dumps(compact, ensure_ascii=False)}"
    )

    if llm_fn is not None:
        try:
            parsed = _parse_llm_summary_json(llm_fn(prompt))
            if parsed:
                return parsed
        except Exception as e:
            logger.warning(f"[ReportGenerator] Injected llm_fn summary failed: {e}")
        return _build_fallback_summary(metrics)

    api_key = (settings.GEMINI_API_KEY or "").strip()
    if not api_key or api_key.startswith("test-"):
        return _build_fallback_summary(metrics)

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        candidates = []
        for m in (settings.GEMINI_MODEL, "gemini-2.5-flash", "gemini-flash-latest"):
            if m and m not in candidates:
                candidates.append(m)

        for model in candidates:
            try:
                resp = client.models.generate_content(model=model, contents=prompt)
                text = getattr(resp, "text", None) or ""
                parsed = _parse_llm_summary_json(text)
                if parsed:
                    return parsed
            except Exception as model_err:
                logger.warning(f"[ReportGenerator] Gemini model {model} summary failed: {model_err}")
    except Exception as e:
        logger.warning(f"[ReportGenerator] Gemini summary setup failed: {e}")

    return _build_fallback_summary(metrics)


# ── 2. Headless Matplotlib Trend Charts ─────────────────────────────────────

def _fig_to_png_bytes(fig: Figure) -> bytes:
    buf = io.BytesIO()
    canvas = FigureCanvasAgg(fig)
    canvas.print_png(buf)
    fig.clear()
    return buf.getvalue()


def render_trend_charts(metrics: Dict[str, Any]) -> Dict[str, bytes]:
    """Render headless, thread-safe PNG trend charts from `daily_trends`."""
    trends = metrics.get("daily_trends") or []
    thresholds = (metrics.get("quality") or {}).get("thresholds") or {}

    dates = [_short_date(d.get("date", "")) for d in trends]
    periods = [d.get("period", "current") for d in trends]
    queries = [int(d.get("queries") or 0) for d in trends]
    hit_rates = [
        round(float(d["cache_hit_rate"]) * 100.0, 1) if d.get("cache_hit_rate") is not None else None
        for d in trends
    ]
    faiths = [
        round(float(d["avg_faithfulness"]) * 100.0, 1) if d.get("avg_faithfulness") is not None else None
        for d in trends
    ]
    paks = [
        round(float(d["avg_precision_at_k"]) * 100.0, 1) if d.get("avg_precision_at_k") is not None else None
        for d in trends
    ]
    latencies = [
        float(d["avg_latency_ms"]) if d.get("avg_latency_ms") is not None else None
        for d in trends
    ]
    err_rates = [
        round(float(d["error_rate"]) * 100.0, 1) if d.get("error_rate") is not None else None
        for d in trends
    ]

    # Chart 1: 14-day Daily Queries & Cache Hit Rate
    fig1 = Figure(figsize=(8.2, 3.2), dpi=140)
    ax1 = fig1.add_subplot(111)
    x = list(range(len(dates)))
    if not dates or sum(queries) == 0:
        ax1.text(0.5, 0.5, "No query activity in the 14-day window", ha="center", va="center", color="#64748b", fontsize=10)
        ax1.set_xticks([])
        ax1.set_yticks([])
        ax1.set_title("Daily Queries & Cache Hit Rate (14 Days)", fontsize=10.5, fontweight="bold", color="#0f172a")
    else:
        bar_colors = ["#94a3b8" if p == "previous" else "#0f766e" for p in periods]
        ax1.bar(x, queries, color=bar_colors, alpha=0.88, label="Queries (gray=prev 7d, teal=cur 7d)")
        ax1.set_ylabel("Queries", fontsize=9, color="#0f172a")
        ax1.set_xticks(x)
        ax1.set_xticklabels(dates, rotation=35, ha="right", fontsize=7.5)
        ax1.grid(axis="y", linestyle="--", alpha=0.35)
        ax1.set_title("Daily Queries & Cache Hit Rate (14 Days)", fontsize=10.5, fontweight="bold", color="#0f172a")

        ax1_r = ax1.twinx()
        valid_hr = [(xi, v) for xi, v in zip(x, hit_rates) if v is not None]
        if valid_hr:
            ax1_r.plot(
                [p[0] for p in valid_hr],
                [p[1] for p in valid_hr],
                color="#d97706",
                marker="o",
                linewidth=2.0,
                markersize=4,
                label="Cache Hit Rate (%)",
            )
            ax1_r.set_ylim(0, 105)
            ax1_r.set_ylabel("Cache Hit Rate (%)", fontsize=9, color="#b45309")

        if len(x) >= 8:
            ax1.axvline(x=6.5, color="#cbd5e1", linestyle=":", linewidth=1.2)
    fig1.tight_layout()
    usage_png = _fig_to_png_bytes(fig1)

    # Chart 2: Quality (Faithfulness & P@K) + Latency & Error Rate
    fig2 = Figure(figsize=(8.6, 3.2), dpi=140)
    ax_q = fig2.add_subplot(121)
    ax_l = fig2.add_subplot(122)

    valid_f = [(xi, v) for xi, v in zip(x, faiths) if v is not None]
    valid_p = [(xi, v) for xi, v in zip(x, paks) if v is not None]
    if not valid_f and not valid_p:
        ax_q.text(0.5, 0.5, "No quality scores recorded", ha="center", va="center", color="#64748b", fontsize=9.5)
        ax_q.set_xticks([])
        ax_q.set_yticks([])
    else:
        if valid_f:
            ax_q.plot([p[0] for p in valid_f], [p[1] for p in valid_f], color="#0f766e", marker="o", linewidth=1.8, markersize=3.5, label="Faithfulness")
        if valid_p:
            ax_q.plot([p[0] for p in valid_p], [p[1] for p in valid_p], color="#2563eb", marker="s", linewidth=1.8, markersize=3.5, label="Precision@K")
        min_f = thresholds.get("min_faithfulness")
        min_p = thresholds.get("min_precision_at_k")
        if min_f is not None:
            ax_q.axhline(float(min_f) * 100.0, color="#0f766e", linestyle="--", alpha=0.45, linewidth=1.0)
        if min_p is not None:
            ax_q.axhline(float(min_p) * 100.0, color="#2563eb", linestyle="--", alpha=0.45, linewidth=1.0)
        ax_q.set_ylim(0, 105)
        ax_q.set_ylabel("Score (%)", fontsize=8.5)
        ax_q.set_xticks(x[::2] if len(x) > 7 else x)
        ax_q.set_xticklabels([dates[i] for i in (x[::2] if len(x) > 7 else x)], rotation=35, ha="right", fontsize=7)
        ax_q.grid(True, linestyle="--", alpha=0.35)
        ax_q.legend(loc="lower left", fontsize=7.5)
    ax_q.set_title("Quality Trends (%)", fontsize=10, fontweight="bold", color="#0f172a")

    valid_lat = [(xi, v) for xi, v in zip(x, latencies) if v is not None]
    valid_err = [(xi, v) for xi, v in zip(x, err_rates) if v is not None]
    if not valid_lat and not valid_err:
        ax_l.text(0.5, 0.5, "No latency/error data recorded", ha="center", va="center", color="#64748b", fontsize=9.5)
        ax_l.set_xticks([])
        ax_l.set_yticks([])
    else:
        if valid_lat:
            ax_l.plot([p[0] for p in valid_lat], [p[1] for p in valid_lat], color="#0f766e", marker="o", linewidth=1.8, markersize=3.5, label="Avg Latency (ms)")
            ax_l.set_ylabel("Latency (ms)", fontsize=8.5, color="#0f766e")
        ax_l.set_xticks(x[::2] if len(x) > 7 else x)
        ax_l.set_xticklabels([dates[i] for i in (x[::2] if len(x) > 7 else x)], rotation=35, ha="right", fontsize=7)
        ax_l.grid(True, linestyle="--", alpha=0.35)
        if valid_err:
            ax_l_r = ax_l.twinx()
            ax_l_r.bar([p[0] for p in valid_err], [p[1] for p in valid_err], color="#ef4444", alpha=0.35, width=0.5, label="Error Rate (%)")
            ax_l_r.set_ylim(0, max(100.0, max(p[1] for p in valid_err) * 1.2))
            ax_l_r.set_ylabel("Error Rate (%)", fontsize=8.5, color="#dc2626")
    ax_l.set_title("Avg Latency (ms) & Error Rate (%)", fontsize=10, fontweight="bold", color="#0f172a")

    fig2.tight_layout()
    quality_png = _fig_to_png_bytes(fig2)

    return {"usage_cache": usage_png, "quality_latency": quality_png}


# ── 3. Self-Contained HTML Report ───────────────────────────────────────────

def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val))


def _html_table(headers: List[str], rows: List[List[str]], empty_msg: str = "None recorded.") -> str:
    if not rows:
        return f'<p class="muted">{_esc(empty_msg)}</p>'
    th = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    trs = []
    for row in rows:
        tds = "".join(f"<td>{_esc(cell)}</td>" for cell in row)
        trs.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(trs)}</tbody></table>"


def render_html_report(
    metrics: Dict[str, Any],
    summary_data: Dict[str, Any],
    charts: Dict[str, bytes],
    *,
    job_meta: Optional[Dict[str, Any]] = None,
) -> str:
    """Render a self-contained HTML digest report containing all 8 sections."""
    period = metrics.get("period", {})
    adoption = metrics.get("adoption", {})
    gaps = metrics.get("knowledge_gaps", {})
    quality = metrics.get("quality", {})
    efficiency = metrics.get("efficiency", {})
    doc_health = metrics.get("document_health", {})
    security = metrics.get("security", {})
    job = job_meta or {}

    usage_b64 = base64.b64encode(charts.get("usage_cache", b"")).decode("ascii")
    qual_b64 = base64.b64encode(charts.get("quality_latency", b"")).decode("ascii")

    recs_html = "".join(
        f"<li>{_esc(rec)}</li>" for rec in (summary_data.get("recommendations") or [])
    )
    source_label = "Gemini AI" if summary_data.get("source") == "gemini" else "Deterministic Fallback"

    flags = quality.get("threshold_flags") or []
    alerts_html = ""
    if flags:
        items = "".join(f"<li>{_esc(f.get('message', ''))}</li>" for f in flags)
        alerts_html = f'<div class="alert"><strong>Quality &amp; Reliability Threshold Alerts ({len(flags)}):</strong><ul>{items}</ul></div>'
    else:
        alerts_html = '<div class="ok-banner">All quality and reliability metrics are within configured thresholds.</div>'

    role_rows = [[k, _fmt_int(v)] for k, v in (adoption.get("usage_by_role") or {}).items()]
    dept_rows = [[k, _fmt_int(v)] for k, v in (adoption.get("usage_by_department") or {}).items()]
    day_rows = [[d.get("day", ""), _fmt_int(d.get("count"))] for d in (adoption.get("busiest_days") or [])[:5]]
    hour_rows = [[h.get("label", ""), _fmt_int(h.get("count"))] for h in (adoption.get("busiest_hours") or [])[:5]]

    unanswered_rows = [
        [g.get("question", ""), _fmt_int(g.get("count")), g.get("reason", ""), g.get("suggested_action", "")]
        for g in (gaps.get("unanswered_or_low_confidence") or [])
    ]
    thumbs_rows = [
        [
            g.get("question", ""),
            _fmt_int(g.get("count")),
            "; ".join(g.get("comments") or []) or "—",
            g.get("suggested_action", ""),
        ]
        for g in (gaps.get("thumbs_down_questions") or [])
    ]

    quality_rows = [
        ["Faithfulness (RAGAS)", _fmt_wow_delta(quality.get("faithfulness"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_faithfulness")) + " min"],
        ["Precision@K", _fmt_wow_delta(quality.get("precision_at_k"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_precision_at_k")) + " min"],
        ["Recall@K", _fmt_wow_delta(quality.get("recall_at_k"), kind="pct"), "—"],
        ["MRR", _fmt_wow_delta(quality.get("mrr"), kind="pct"), "—"],
        ["Hit@K Rate", _fmt_wow_delta(quality.get("hit_at_k_rate"), kind="pct"), "—"],
        ["Citation Share", _fmt_wow_delta(quality.get("citation_rate"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_citation_rate")) + " min"],
        ["Error Rate", _fmt_wow_delta(quality.get("error_rate"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("max_error_rate")) + " max"],
    ]

    eff_rows = [
        ["Cache Hit Rate", _fmt_wow_delta(efficiency.get("cache_hit_rate"), kind="pct")],
        ["LLM Calls Avoided", _fmt_wow_delta(efficiency.get("llm_calls_avoided"), kind="int")],
        ["Cache Hits / Misses (7d)", f"{_fmt_int((efficiency.get('cache_hits') or {}).get('current'))} / {_fmt_int((efficiency.get('cache_misses') or {}).get('current'))}"],
        ["Avg Latency", _fmt_wow_delta(efficiency.get("avg_latency_ms"), kind="ms")],
        ["P95 Latency", _fmt_wow_delta(efficiency.get("p95_latency_ms"), kind="ms")],
        ["Cache Hit vs Miss Avg Latency", f"{_fmt_ms(efficiency.get('avg_cache_hit_latency_ms'))} vs {_fmt_ms(efficiency.get('avg_cache_miss_latency_ms'))}"],
        ["Answered Queries (7d)", _fmt_int(efficiency.get("answered_queries"))],
        ["Estimated Time Saved", f"{efficiency.get('estimated_minutes_saved', 0):.1f} min ({efficiency.get('estimated_hours_saved', 0):.2f} hrs)"],
    ]

    most_doc_rows = [[d.get("title", ""), d.get("department", ""), _fmt_int(d.get("retrieval_count"))] for d in (doc_health.get("most_retrieved") or [])]
    least_doc_rows = [[d.get("title", ""), d.get("department", ""), _fmt_int(d.get("retrieval_count"))] for d in (doc_health.get("least_retrieved") or [])]
    stale_doc_rows = [
        [d.get("title", ""), d.get("department", ""), str(d.get("last_updated_at", ""))[:10], str(d.get("last_retrieved_at") or "Never")[:10]]
        for d in (doc_health.get("stale_documents_90d") or [])
    ]
    failed_doc_rows = [
        [d.get("title", ""), d.get("filename", ""), d.get("processing_status", ""), _fmt_int(d.get("chunk_count"))]
        for d in (doc_health.get("failed_documents") or [])
    ]

    sec_summary_rows = [
        ["JWT / Auth Rejections (401)", _fmt_wow_delta(security.get("auth_rejected_count"), kind="int")],
        ["Access Denied Events (403)", _fmt_wow_delta(security.get("access_denied_count"), kind="int")],
        ["Document Uploads", _fmt_wow_delta(security.get("document_uploads_count"), kind="int")],
        ["Document Updates / Reprocesses", _fmt_wow_delta(security.get("document_updates_count"), kind="int")],
        ["Document Deletes", _fmt_wow_delta(security.get("document_deletes_count"), kind="int")],
    ]
    doc_act_rows = [
        [a.get("event_type", ""), a.get("resource_name", ""), f"{a.get('actor_label', 'Unknown')} ({a.get('actor_role', '')})", str(a.get("created_at", ""))[:19]]
        for a in (security.get("recent_document_activity") or [])[:15]
    ]
    denied_rows = [
        [f"{d.get('actor_label', 'Unknown')} ({d.get('actor_role', '')})", d.get("resource_name", ""), d.get("reason", ""), str(d.get("created_at", ""))[:19]]
        for d in (security.get("recent_access_denied") or [])[:10]
    ]

    generated_at = job.get("finished_at") or job.get("started_at") or datetime.now(timezone.utc).isoformat()
    job_status = job.get("status", "completed")
    trigger_mode = job.get("trigger", "manual")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>EKMS Weekly Digest — {_esc(period.get('week_key', ''))}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #1e293b; background: #f8fafc; margin: 0; padding: 24px; line-height: 1.5; }}
  .container {{ max-width: 920px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden; }}
  .header {{ background: #0f766e; color: #ffffff; padding: 24px 28px; }}
  .header h1 {{ margin: 0 0 6px 0; font-size: 22px; }}
  .header p {{ margin: 0; opacity: 0.9; font-size: 13.5px; }}
  .content {{ padding: 24px 28px; }}
  h2 {{ color: #0f766e; font-size: 16px; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px; margin-top: 28px; margin-bottom: 12px; }}
  h3 {{ color: #334155; font-size: 13.5px; margin: 14px 0 6px 0; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 16px; }}
  .card {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px 14px; }}
  .card .label {{ font-size: 11.5px; color: #64748b; text-transform: uppercase; letter-spacing: 0.04em; }}
  .card .val {{ font-size: 18px; font-weight: 700; color: #0f172a; margin-top: 4px; }}
  .card .sub {{ font-size: 12px; color: #475569; margin-top: 2px; }}
  .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; margin-bottom: 12px; }}
  th {{ background: #0f766e; color: #ffffff; text-align: left; padding: 7px 10px; font-weight: 600; }}
  td {{ border-bottom: 1px solid #e2e8f0; padding: 7px 10px; vertical-align: top; }}
  tr:nth-child(even) td {{ background: #f8fafc; }}
  .alert {{ background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; padding: 12px 14px; border-radius: 8px; margin-bottom: 12px; font-size: 13px; }}
  .ok-banner {{ background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; padding: 10px 14px; border-radius: 8px; margin-bottom: 12px; font-size: 13px; }}
  .assumption {{ background: #fffbeb; border: 1px solid #fde68a; color: #92400e; padding: 9px 12px; border-radius: 6px; font-size: 12px; margin: 8px 0 12px 0; }}
  .chart {{ width: 100%; max-width: 840px; border: 1px solid #e2e8f0; border-radius: 8px; margin: 10px 0 14px 0; }}
  .badge {{ display: inline-block; background: #ccfbf1; color: #115e59; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }}
  .muted {{ color: #64748b; font-size: 12.5px; }}
  .footer {{ background: #f1f5f9; border-top: 1px solid #e2e8f0; padding: 14px 28px; font-size: 12px; color: #475569; }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>EKMS Weekly Operations &amp; RAG Digest</h1>
    <p>Reporting Window: {_esc(period.get('label', ''))}</p>
  </div>
  <div class="content">
    <h2>1. Executive Summary <span class="badge">{_esc(source_label)}</span></h2>
    <p>{_esc(summary_data.get('summary', ''))}</p>
    <h3>Recommended Actions</h3>
    <ul>{recs_html}</ul>

    <h2>2. Adoption &amp; Usage</h2>
    <div class="grid">
      <div class="card"><div class="label">Total Queries (7d)</div><div class="val">{_fmt_int((adoption.get('total_queries') or {}).get('current'))}</div><div class="sub">{_esc(_fmt_wow_delta(adoption.get('total_queries')))}</div></div>
      <div class="card"><div class="label">Active Users (7d)</div><div class="val">{_fmt_int((adoption.get('active_users') or {}).get('current'))}</div><div class="sub">{_esc(_fmt_wow_delta(adoption.get('active_users')))}</div></div>
      <div class="card"><div class="label">Cache Hit Rate</div><div class="val">{_fmt_pct((efficiency.get('cache_hit_rate') or {}).get('current'))}</div><div class="sub">{_fmt_int((efficiency.get('llm_calls_avoided') or {}).get('current'))} LLM calls avoided</div></div>
      <div class="card"><div class="label">Total Documents</div><div class="val">{_fmt_int(doc_health.get('total_documents'))}</div><div class="sub">{_fmt_int(doc_health.get('stale_documents_count'))} stale (&gt;{doc_health.get('stale_days_threshold', 90)}d)</div></div>
    </div>
    {f'<img class="chart" src="data:image/png;base64,{usage_b64}" alt="Daily queries and cache hit rate" />' if usage_b64 else ''}
    <div class="two-col">
      <div><h3>Usage by Role (Totals Only)</h3>{_html_table(["Role", "Queries"], role_rows)}</div>
      <div><h3>Usage by Department (Totals Only)</h3>{_html_table(["Department", "Queries"], dept_rows)}</div>
    </div>
    <div class="two-col">
      <div><h3>Busiest Days</h3>{_html_table(["Day", "Queries"], day_rows)}</div>
      <div><h3>Busiest Hours (UTC)</h3>{_html_table(["Hour", "Queries"], hour_rows)}</div>
    </div>

    <h2>3. Knowledge Gaps</h2>
    <h3>Top Unanswered / Low-Confidence Questions</h3>
    {_html_table(["Question", "Count", "Reason", "Suggested Action"], unanswered_rows, "No unanswered or low-confidence queries this week.")}
    <h3>Thumbs-Down Feedback Questions</h3>
    {_html_table(["Question", "Count", "User Comments", "Suggested Action"], thumbs_rows, "No thumbs-down feedback recorded this week.")}

    <h2>4. Answer Quality &amp; Trust</h2>
    {alerts_html}
    {_html_table(["Metric", "Current vs Previous 7d", "Threshold"], quality_rows)}
    <p class="muted">RAGAS evaluation coverage this week: {_fmt_pct(quality.get('ragas_coverage'))} ({_fmt_int(quality.get('ragas_sample_count'))} sample(s)).</p>
    {f'<img class="chart" src="data:image/png;base64,{qual_b64}" alt="Quality and latency trends" />' if qual_b64 else ''}

    <h2>5. Efficiency &amp; Cost</h2>
    {_html_table(["Metric", "Value / Comparison"], eff_rows)}
    <div class="assumption"><strong>Time-Saved Model:</strong> {_esc(efficiency.get('time_saved_assumption', ''))}</div>

    <h2>6. Document Health</h2>
    <div class="two-col">
      <div><h3>Most Retrieved (7d)</h3>{_html_table(["Document", "Department", "Retrievals"], most_doc_rows, "No retrievals recorded.")}</div>
      <div><h3>Least Retrieved (Completed)</h3>{_html_table(["Document", "Department", "Retrievals"], least_doc_rows, "No completed documents.")}</div>
    </div>
    <h3>Stale Documents (Not Updated or Retrieved in {doc_health.get('stale_days_threshold', 90)} Days)</h3>
    {_html_table(["Document", "Department", "Last Updated", "Last Retrieved"], stale_doc_rows, "No stale documents found.")}
    <h3>OCR / Parsing Failures &amp; Zero-Chunk Documents</h3>
    {_html_table(["Title", "Filename", "Status", "Chunks"], failed_doc_rows, "No OCR or parsing failures.")}

    <h2>7. Security &amp; Access</h2>
    {_html_table(["Event Category", "Current vs Previous 7d"], sec_summary_rows)}
    <h3>Recent Document Activity (With Actor)</h3>
    {_html_table(["Action", "Document", "Actor", "Timestamp (UTC)"], doc_act_rows, "No document lifecycle events recorded this week.")}
    <h3>Recent Access-Denied Events (HTTP 403)</h3>
    {_html_table(["Actor", "Resource", "Reason", "Timestamp (UTC)"], denied_rows, "No access-denied events recorded this week.")}
    <p class="muted">{_esc(security.get('note', ''))}</p>
  </div>
  <div class="footer">
    <strong>8. Operations Footer</strong> &mdash;
    Week: {_esc(period.get('week_key', ''))} |
    Job Status: {_esc(job_status)} |
    Trigger: {_esc(trigger_mode)} |
    Run Time: {_esc(str(generated_at)[:19])} UTC
  </div>
</div>
</body>
</html>"""


# ── 4. ReportLab PDF Report ─────────────────────────────────────────────────

def _pdf_table(headers: List[str], rows: List[List[str]], col_widths: List[float], body_style: ParagraphStyle, hdr_style: ParagraphStyle) -> Table:
    data = [[Paragraph(xml_escape(h), hdr_style) for h in headers]]
    for row in rows:
        data.append([Paragraph(xml_escape(str(cell)), body_style) for cell in row])
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f766e")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    return tbl


def _pdf_chart_flowable(png_bytes: bytes, target_width: float = 6.7 * inch) -> Optional[RLImage]:
    if not png_bytes:
        return None
    buf = io.BytesIO(png_bytes)
    reader = ImageReader(buf)
    iw, ih = reader.getSize()
    if iw <= 0:
        return None
    buf.seek(0)
    return RLImage(buf, width=target_width, height=target_width * (ih / iw))


def render_pdf_report(
    metrics: Dict[str, Any],
    summary_data: Dict[str, Any],
    charts: Dict[str, bytes],
    *,
    job_meta: Optional[Dict[str, Any]] = None,
) -> bytes:
    """Render all 8 weekly digest sections + charts into PDF bytes via ReportLab."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.65 * inch,
        rightMargin=0.65 * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        title=f"EKMS Weekly Digest {(metrics.get('period') or {}).get('week_key', '')}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("EkmsTitle", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=16, textColor=colors.HexColor("#0f766e"), spaceAfter=4)
    sub_style = ParagraphStyle("EkmsSub", parent=styles["Normal"], fontName="Helvetica", fontSize=9.5, textColor=colors.HexColor("#475569"), spaceAfter=10)
    h2_style = ParagraphStyle("EkmsH2", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=12, textColor=colors.HexColor("#0f766e"), spaceBefore=10, spaceAfter=4)
    h3_style = ParagraphStyle("EkmsH3", parent=styles["Heading3"], fontName="Helvetica-Bold", fontSize=10, textColor=colors.HexColor("#334155"), spaceBefore=6, spaceAfter=3)
    body_style = ParagraphStyle("EkmsBody", parent=styles["Normal"], fontName="Helvetica", fontSize=9, leading=12.5, textColor=colors.HexColor("#1e293b"))
    tbl_hdr = ParagraphStyle("EkmsTblHdr", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=colors.white)
    tbl_cell = ParagraphStyle("EkmsTblCell", parent=styles["Normal"], fontName="Helvetica", fontSize=8, leading=10.5, textColor=colors.HexColor("#1e293b"))
    alert_style = ParagraphStyle("EkmsAlert", parent=body_style, textColor=colors.HexColor("#991b1b"))
    muted_style = ParagraphStyle("EkmsMuted", parent=body_style, fontSize=8, textColor=colors.HexColor("#64748b"))

    period = metrics.get("period", {})
    adoption = metrics.get("adoption", {})
    gaps = metrics.get("knowledge_gaps", {})
    quality = metrics.get("quality", {})
    efficiency = metrics.get("efficiency", {})
    doc_health = metrics.get("document_health", {})
    security = metrics.get("security", {})
    job = job_meta or {}
    w_full = 7.2 * inch

    story: List[Any] = [
        Paragraph("EKMS Weekly Operations &amp; RAG Digest", title_style),
        Paragraph(xml_escape(f"Reporting Window: {period.get('label', '')}"), sub_style),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1")),
        Spacer(1, 6),
    ]

    # 1. Executive Summary
    src_tag = "Gemini AI" if summary_data.get("source") == "gemini" else "Deterministic Fallback"
    story.append(Paragraph(f"1. Executive Summary ({xml_escape(src_tag)})", h2_style))
    story.append(Paragraph(xml_escape(summary_data.get("summary", "")), body_style))
    story.append(Spacer(1, 4))
    for rec in (summary_data.get("recommendations") or []):
        story.append(Paragraph(f"&bull; {xml_escape(rec)}", body_style))

    # 2. Adoption & Usage
    story.append(Paragraph("2. Adoption &amp; Usage", h2_style))
    adopt_rows = [
        ["Total Queries", _fmt_wow_delta(adoption.get("total_queries"))],
        ["Active Users", _fmt_wow_delta(adoption.get("active_users"))],
        ["Usage by Role", ", ".join(f"{k}: {v}" for k, v in (adoption.get("usage_by_role") or {}).items()) or "None"],
        ["Usage by Department", ", ".join(f"{k}: {v}" for k, v in (adoption.get("usage_by_department") or {}).items()) or "None"],
        ["Busiest Days", ", ".join(f"{d['day']} ({d['count']})" for d in (adoption.get("busiest_days") or [])[:3]) or "None"],
        ["Busiest Hours (UTC)", ", ".join(f"{h['label']} ({h['count']})" for h in (adoption.get("busiest_hours") or [])[:3]) or "None"],
    ]
    story.append(_pdf_table(["Metric", "Value (Totals Only)"], adopt_rows, [2.1 * inch, w_full - 2.1 * inch], tbl_cell, tbl_hdr))
    usage_img = _pdf_chart_flowable(charts.get("usage_cache", b""))
    if usage_img:
        story.extend([Spacer(1, 6), usage_img])

    # 3. Knowledge Gaps
    story.append(Paragraph("3. Knowledge Gaps", h2_style))
    unanswered = gaps.get("unanswered_or_low_confidence") or []
    if unanswered:
        u_rows = [[g.get("question", ""), str(g.get("count", 0)), g.get("reason", ""), g.get("suggested_action", "")] for g in unanswered[:8]]
        story.append(_pdf_table(["Unanswered / Low-Confidence Question", "Count", "Reason", "Suggested Action"], u_rows, [2.4 * inch, 0.55 * inch, 1.15 * inch, 3.1 * inch], tbl_cell, tbl_hdr))
    else:
        story.append(Paragraph("No unanswered or low-confidence queries this week.", muted_style))
    story.append(Spacer(1, 4))
    thumbs = gaps.get("thumbs_down_questions") or []
    if thumbs:
        t_rows = [[g.get("question", ""), str(g.get("count", 0)), "; ".join(g.get("comments") or []) or "-", g.get("suggested_action", "")] for g in thumbs[:8]]
        story.append(_pdf_table(["Thumbs-Down Question", "Count", "Comments", "Suggested Action"], t_rows, [2.2 * inch, 0.55 * inch, 1.75 * inch, 2.7 * inch], tbl_cell, tbl_hdr))
    else:
        story.append(Paragraph("No thumbs-down feedback recorded this week.", muted_style))

    # 4. Answer Quality & Trust
    story.append(Paragraph("4. Answer Quality &amp; Trust", h2_style))
    for flag in (quality.get("threshold_flags") or []):
        story.append(Paragraph(f"ALERT: {xml_escape(flag.get('message', ''))}", alert_style))
    q_rows = [
        ["Faithfulness (RAGAS)", _fmt_wow_delta(quality.get("faithfulness"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_faithfulness")) + " min"],
        ["Precision@K", _fmt_wow_delta(quality.get("precision_at_k"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_precision_at_k")) + " min"],
        ["Citation Share", _fmt_wow_delta(quality.get("citation_rate"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("min_citation_rate")) + " min"],
        ["Error Rate", _fmt_wow_delta(quality.get("error_rate"), kind="pct"), _fmt_pct((quality.get("thresholds") or {}).get("max_error_rate")) + " max"],
    ]
    story.append(_pdf_table(["Metric", "Current vs Previous 7d", "Threshold"], q_rows, [2.0 * inch, 3.5 * inch, 1.7 * inch], tbl_cell, tbl_hdr))
    qual_img = _pdf_chart_flowable(charts.get("quality_latency", b""))
    if qual_img:
        story.extend([Spacer(1, 6), qual_img])

    # 5. Efficiency & Cost
    story.append(Paragraph("5. Efficiency &amp; Cost", h2_style))
    eff_rows = [
        ["Cache Hit Rate", _fmt_wow_delta(efficiency.get("cache_hit_rate"), kind="pct")],
        ["LLM Calls Avoided", _fmt_wow_delta(efficiency.get("llm_calls_avoided"))],
        ["Avg / P95 Latency", f"{_fmt_ms((efficiency.get('avg_latency_ms') or {}).get('current'))} / {_fmt_ms((efficiency.get('p95_latency_ms') or {}).get('current'))}"],
        ["Estimated Time Saved", f"{efficiency.get('estimated_minutes_saved', 0):.1f} min ({efficiency.get('estimated_hours_saved', 0):.2f} hrs)"],
    ]
    story.append(_pdf_table(["Metric", "Value"], eff_rows, [2.2 * inch, w_full - 2.2 * inch], tbl_cell, tbl_hdr))
    story.append(Spacer(1, 3))
    story.append(Paragraph(xml_escape(efficiency.get("time_saved_assumption", "")), muted_style))

    # 6. Document Health
    story.append(Paragraph("6. Document Health", h2_style))
    dh_rows = [
        ["Total Documents", _fmt_int(doc_health.get("total_documents"))],
        ["Most Retrieved (7d)", ", ".join(f"{d['title']} ({d['retrieval_count']})" for d in (doc_health.get("most_retrieved") or [])[:3]) or "None"],
        ["Least Retrieved (Completed)", ", ".join(f"{d['title']} ({d['retrieval_count']})" for d in (doc_health.get("least_retrieved") or [])[:3]) or "None"],
        [f"Stale Docs (>{doc_health.get('stale_days_threshold', 90)}d)", str(doc_health.get("stale_documents_count", 0))],
        ["OCR / Parsing Failures", ", ".join(d.get("title", "") for d in (doc_health.get("failed_documents") or [])[:5]) or "None"],
    ]
    story.append(_pdf_table(["Check", "Summary"], dh_rows, [2.2 * inch, w_full - 2.2 * inch], tbl_cell, tbl_hdr))

    # 7. Security & Access
    story.append(Paragraph("7. Security &amp; Access", h2_style))
    sec_rows = [
        ["Auth Rejections (401)", _fmt_wow_delta(security.get("auth_rejected_count"))],
        ["Access Denied (403)", _fmt_wow_delta(security.get("access_denied_count"))],
        ["Document Uploads / Updates / Deletes", f"{_fmt_int((security.get('document_uploads_count') or {}).get('current'))} / {_fmt_int((security.get('document_updates_count') or {}).get('current'))} / {_fmt_int((security.get('document_deletes_count') or {}).get('current'))}"],
    ]
    story.append(_pdf_table(["Security Event", "Current vs Previous 7d"], sec_rows, [2.6 * inch, w_full - 2.6 * inch], tbl_cell, tbl_hdr))
    doc_acts = security.get("recent_document_activity") or []
    if doc_acts:
        story.append(Paragraph("Recent Document Activity (With Actor)", h3_style))
        act_rows = [[a.get("event_type", ""), a.get("resource_name", ""), f"{a.get('actor_label', 'Unknown')} ({a.get('actor_role', '')})", str(a.get("created_at", ""))[:19]] for a in doc_acts[:8]]
        story.append(_pdf_table(["Action", "Document", "Actor", "Timestamp"], act_rows, [1.3 * inch, 2.3 * inch, 2.1 * inch, 1.5 * inch], tbl_cell, tbl_hdr))
    story.append(Spacer(1, 3))
    story.append(Paragraph(xml_escape(security.get("note", "")), muted_style))

    # 8. Operations Footer
    generated_at = job.get("finished_at") or job.get("started_at") or datetime.now(timezone.utc).isoformat()
    story.extend([
        Spacer(1, 8),
        HRFlowable(width="100%", thickness=0.8, color=colors.HexColor("#cbd5e1")),
        Spacer(1, 4),
        Paragraph(
            xml_escape(
                f"8. Operations Footer — Week: {period.get('week_key', '')} | "
                f"Status: {job.get('status', 'completed')} | "
                f"Trigger: {job.get('trigger', 'manual')} | "
                f"Run Time: {str(generated_at)[:19]} UTC"
            ),
            muted_style,
        ),
    ])

    doc.build(story)
    return buf.getvalue()


# ── 5. Disk & Supabase Persistence + Orchestrator ───────────────────────────

def save_report_files(
    week_key: str,
    html_content: str,
    pdf_bytes: bytes,
    *,
    output_dir: Optional[Path] = None,
) -> Tuple[str, str]:
    base = Path(output_dir) if output_dir is not None else Path(settings.REPORTS_OUTPUT_DIR)
    target_dir = base / week_key
    target_dir.mkdir(parents=True, exist_ok=True)
    html_path = target_dir / f"weekly_digest_{week_key}.html"
    pdf_path = target_dir / f"weekly_digest_{week_key}.pdf"
    html_path.write_text(html_content, encoding="utf-8")
    pdf_path.write_bytes(pdf_bytes)
    return str(html_path), str(pdf_path)


def persist_report(
    supabase,
    metrics: Dict[str, Any],
    summary_data: Dict[str, Any],
    html_content: str,
    html_path: str,
    pdf_path: str,
    email_result: Dict[str, Any],
    webhook_result: Dict[str, Any],
    *,
    report_id: Optional[str] = None,
) -> Dict[str, Any]:
    period = metrics.get("period", {})
    row = {
        "id": report_id or str(uuid.uuid4()),
        "week_key": period.get("week_key", ""),
        "period_start": period.get("week_start"),
        "period_end": period.get("week_end"),
        "period_label": period.get("label", ""),
        "metrics_json": metrics,
        "executive_summary": summary_data.get("summary", ""),
        "recommendations": summary_data.get("recommendations") or [],
        "summary_source": summary_data.get("source", "fallback"),
        "html_path": html_path,
        "pdf_path": pdf_path,
        "html_content": html_content,
        "email_status": email_result.get("status", "skipped"),
        "email_recipients": email_result.get("recipients") or [],
        "webhook_status": webhook_result.get("status", "skipped"),
    }
    resp = supabase.table("reports").insert(row).execute()
    return resp.data[0] if resp.data else row


def generate_and_deliver_report(
    supabase,
    metrics: Dict[str, Any],
    *,
    job_meta: Optional[Dict[str, Any]] = None,
    deliver: bool = True,
    output_dir: Optional[Path] = None,
    llm_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Generate executive summary, charts, HTML & PDF, deliver optionally, and persist."""
    period = metrics.get("period", {})
    week_key = period.get("week_key") or datetime.now(timezone.utc).strftime("%Y-W%W")
    report_id = str(uuid.uuid4())

    summary_data = generate_executive_summary(metrics, llm_fn=llm_fn)
    charts = render_trend_charts(metrics)
    html_content = render_html_report(metrics, summary_data, charts, job_meta=job_meta)
    pdf_bytes = render_pdf_report(metrics, summary_data, charts, job_meta=job_meta)
    html_path, pdf_path = save_report_files(week_key, html_content, pdf_bytes, output_dir=output_dir)

    if deliver:
        email_result = send_report_email(
            subject=f"EKMS Weekly Digest — {period.get('label') or week_key}",
            html_content=html_content,
            pdf_bytes=pdf_bytes,
            pdf_filename=f"weekly_digest_{week_key}.pdf",
        )
        webhook_result = send_webhook_notification(metrics, summary_data, report_id=report_id)
    else:
        email_result = {"status": "skipped", "recipients": []}
        webhook_result = {"status": "skipped"}

    saved = persist_report(
        supabase,
        metrics,
        summary_data,
        html_content,
        html_path,
        pdf_path,
        email_result,
        webhook_result,
        report_id=report_id,
    )
    return saved
