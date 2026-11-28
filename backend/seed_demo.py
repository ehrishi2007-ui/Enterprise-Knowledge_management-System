"""Seed realistic demo data into an empty EKMS database for the 5-minute demo path.

Usage:
    cd backend
    python seed_demo.py            # seeds only if query_events & metrics_log are empty
    python seed_demo.py --force    # inserts demo rows even if data already exists
"""

import argparse
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.dependencies import get_supabase_client  # noqa: E402


DEMO_DOCS = [
    {
        "id": "11111111-1111-4111-8111-111111111101",
        "title": "Employee Leave & Attendance Policy",
        "filename": "leave_attendance_policy.txt",
        "file_type": "txt",
        "content_type": "text_only",
        "file_size_bytes": 420,
        "storage_path": "demo/leave_attendance_policy.txt",
        "department": "HR",
        "tags": ["policy", "leave", "attendance"],
        "allowed_departments": ["All"],
        "processing_status": "completed",
        "chunk_count": 1,
        "text": (
            "Employees receive 18 days of paid annual leave and 10 days of sick leave per calendar year. "
            "Leave requests of 3 or more consecutive days must be submitted at least 5 business days in advance "
            "through the HR portal. Standard core working hours are 09:30 to 17:30."
        ),
    },
    {
        "id": "11111111-1111-4111-8111-111111111102",
        "title": "Engineering Deployment & Security Standard",
        "filename": "engineering_deployment_standard.txt",
        "file_type": "txt",
        "content_type": "text_only",
        "file_size_bytes": 390,
        "storage_path": "demo/engineering_deployment_standard.txt",
        "department": "Engineering",
        "tags": ["engineering", "security", "deployment"],
        "allowed_departments": ["Engineering"],
        "processing_status": "completed",
        "chunk_count": 1,
        "text": (
            "All production deployments require peer code review, passing automated pytest checks, "
            "and zero secrets committed to Git. Environment credentials must be stored in .env files "
            "excluded by .gitignore and rotated every 90 days."
        ),
    },
]


def seed_demo_data(supabase, *, force: bool = False, index_vectors: bool = True, now: datetime = None) -> dict:
    """Insert deterministic demo documents, query events, metrics, and audit logs."""
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    if not force:
        existing_qe = supabase.table("query_events").select("id").limit(1).execute().data or []
        existing_ml = supabase.table("metrics_log").select("id").limit(1).execute().data or []
        if existing_qe or existing_ml:
            return {"seeded": False, "reason": "existing_activity_present"}

    # 1. Demo documents (skip any already present)
    existing_doc_ids = {
        str(d.get("id"))
        for d in (supabase.table("documents").select("id").execute().data or [])
    }
    docs_inserted = 0
    chunks_to_index = []
    for doc in DEMO_DOCS:
        if doc["id"] in existing_doc_ids:
            continue
        row = {k: v for k, v in doc.items() if k != "text"}
        row["created_at"] = (ref - timedelta(days=10)).isoformat()
        supabase.table("documents").insert(row).execute()
        docs_inserted += 1
        if index_vectors:
            from langchain_core.documents import Document

            chunks_to_index.append(
                Document(
                    page_content=doc["text"],
                    metadata={
                        "document_id": doc["id"],
                        "title": doc["title"],
                        "department": doc["department"],
                        "allowed_departments": ",".join(doc["allowed_departments"]),
                        "allowed_roles": "All",
                        "page": 1,
                    },
                )
            )

    if index_vectors and chunks_to_index:
        try:
            from app.services.chroma_service import chroma_service

            chroma_service.add_documents(chunks_to_index)
        except Exception as e:
            print(f"[seed_demo] Warning: could not index chunks into ChromaDB ({e})")

    # 2. Query events + metrics_log across previous 7d and current 7d
    samples = [
        # Previous 7d (3 queries)
        (11, "00000000-0000-0000-0000-000000000002", "employee", "Engineering", "What is the annual leave policy?", False, 1850, False, 1, False, 0.88, 0.75),
        (10, "00000000-0000-0000-0000-000000000001", "admin", "Operations", "How many sick leave days are allowed?", False, 1620, False, 1, False, 0.91, 0.80),
        (9, "00000000-0000-0000-0000-000000000002", "employee", "Engineering", "What are deployment review rules?", False, 2100, False, 1, False, 0.85, 0.67),
        # Current 7d (6 queries, including 2 cache hits & 1 low-confidence gap)
        (5, "00000000-0000-0000-0000-000000000002", "employee", "Engineering", "What is the annual leave policy?", False, 1740, False, 1, False, 0.92, 0.80),
        (4, "00000000-0000-0000-0000-000000000002", "employee", "Engineering", "What is the annual leave policy?", True, 24, False, 1, False, None, None),
        (3, "00000000-0000-0000-0000-000000000001", "admin", "Operations", "What are core working hours?", False, 1510, False, 1, False, 0.89, 0.75),
        (2, "00000000-0000-0000-0000-000000000001", "admin", "Operations", "What are core working hours?", True, 19, False, 1, False, None, None),
        (1, "deee83ee-5369-4464-862b-7366c5f74b70", "student", "Engineering", "What is the reimbursement SLA for travel?", False, 1420, False, 0, True, 0.65, 0.20),
        (1, "00000000-0000-0000-0000-000000000002", "employee", "Engineering", "What are deployment review rules?", False, 1690, False, 1, False, 0.90, 0.75),
    ]

    events_inserted = 0
    for days_ago, uid, role, dept, q, hit, lat, err, srcs, low_conf, faith, pak in samples:
        ts = (ref - timedelta(days=days_ago)).isoformat()
        supabase.table("query_events").insert({
            "id": str(uuid.uuid4()),
            "user_id": uid,
            "user_role": role,
            "user_department": dept,
            "question": q,
            "cache_hit": hit,
            "latency_ms": lat,
            "had_error": err,
            "source_count": srcs,
            "low_confidence": low_conf,
            "created_at": ts,
        }).execute()
        events_inserted += 1

        if not hit and faith is not None:
            supabase.table("metrics_log").insert({
                "id": str(uuid.uuid4()),
                "question": q,
                "retrieved_chunk_count": srcs,
                "candidate_count": 5,
                "precision_at_k": pak,
                "recall_at_k": 1.0 if srcs else 0.0,
                "mrr": 1.0 if srcs else 0.0,
                "hit_at_k": bool(srcs),
                "faithfulness": faith,
                "answer_relevancy": 0.88,
                "context_precision": pak,
                "ragas_status": "done",
                "response_time_ms": lat,
                "had_error": err,
                "created_at": ts,
            }).execute()

    # 3. Audit events
    audit_samples = [
        ("document_upload", "00000000-0000-0000-0000-000000000001", "admin", "Rachel Collins (Admin)", "document", DEMO_DOCS[0]["id"], DEMO_DOCS[0]["title"], "completed", 2),
        ("access_denied", "deee83ee-5369-4464-862b-7366c5f74b70", "student", "Jordan Lee", "endpoint", None, "/api/admin/reports", "admin_required", 1),
    ]
    for etype, aid, arole, alabel, rtype, rid, rname, reason, d_ago in audit_samples:
        supabase.table("audit_events").insert({
            "id": str(uuid.uuid4()),
            "event_type": etype,
            "actor_id": aid,
            "actor_role": arole,
            "actor_label": alabel,
            "resource_type": rtype,
            "resource_id": rid,
            "resource_name": rname,
            "reason": reason,
            "created_at": (ref - timedelta(days=d_ago)).isoformat(),
        }).execute()

    return {"seeded": True, "documents_inserted": docs_inserted, "query_events_inserted": events_inserted}


def main():
    parser = argparse.ArgumentParser(description="Seed demo data for EKMS.")
    parser.add_argument("--force", action="store_true", help="Insert demo rows even if query data already exists.")
    args = parser.parse_args()
    sb = get_supabase_client()
    result = seed_demo_data(sb, force=args.force)
    print(f"[seed_demo] Result: {result}")


if __name__ == "__main__":
    main()
