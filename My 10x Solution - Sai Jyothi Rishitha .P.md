# My 10x Solution — Sai Jyothi Rishitha .P

**Project:** Enterprise Knowledge Management System (EKMS) — RAG Assistant & Automated Operations Digest
**Track:** FlyRank Internship · Backend Track · Capstone

> **Project Background:** EKMS began as an academic project covering multi-modal document ingestion, Hybrid RAG (ChromaDB + BM25), RBAC, and an evaluation metrics dashboard. For the **FlyRank Backend AI Engineering Intern Capstone**, I designed and built the complete backend operations layer on top of it: an access-scoped answer cache (`query_cache`), per-query and security audit telemetry (`query_events`, `audit_events`), `APScheduler` weekly digest & daily threshold alert jobs with `job_runs` idempotency, automated `ReportLab` PDF + `matplotlib` HTML report generation and email/webhook delivery, an Admin **Reports** UI tab, and a 58-test offline `pytest` suite.

---

## 1. What Problem Am I Solving?

### The Problem
In organizations and academic institutions, critical policies, handbooks, and standard operating procedures are scattered across dozens of PDFs, Word files, and scanned circulars, making it slow for staff and students to find trustworthy answers. At the same time, teams running an internal AI assistant have no visibility into what questions go unanswered, whether the assistant is hallucinating, how much LLM cost is wasted on repeat questions, or which documents are stale or failing OCR. Without automated monitoring, administrators have to manually inspect raw logs and compile weekly status updates by hand.

### Who Has This Problem
- **Employees, students, and faculty** who need quick, accurate, role-authorized answers with exact page citations instead of digging through folders.
- **Knowledge & system administrators** who maintain document repositories and need weekly quality, adoption, security, and cost visibility.

### My 10x Claim
- **10x faster answers on repeated queries & lookup:** Searching across multi-page policy PDFs manually takes **5–10 minutes** per question; EKMS answers with page citations in **~1.5–5 seconds**, and repeat access-scoped queries served from `query_cache` drop to **~20 ms** (>70x faster than an LLM round-trip) while avoiding redundant Gemini API calls.
- **10x faster weekly reporting:** Compiling adoption, RAG quality, knowledge gaps, document health, and security metrics manually takes **hours**; the scheduled APScheduler pipeline aggregates metrics and generates a ready-to-send PDF & HTML executive digest in **seconds**.

### Explicit Non-Goal
EKMS will **not** build a mobile app, multi-tenant billing/payment system, or an unrestricted autonomous agent that modifies external systems—the assistant is strictly scoped to answering from verified internal documents and generating read-only operational reports.

---

## 2. How Did I Implement My Solution?

### Plain-Language Architecture
1. **Document Ingestion & RBAC:** Admins or authorized staff upload PDFs (digital, scanned, or hybrid), DOCX, TXT, or images via FastAPI. Documents are parsed/OCR'd, split into chunks with department and role metadata, embedded locally (`all-MiniLM-L6-v2`), and stored in ChromaDB alongside BM25 keyword indexing.
2. **Access-Scoped Q&A + Caching:** When a user asks a question (`POST /api/chat/ask`), FastAPI checks `query_cache` using a SHA-256 key built from the **normalized question + user's role, department, and filter** so cached answers never leak across access boundaries. On a cache miss, hybrid retrieval (ChromaDB + BM25) filters chunks by user role/department, prompts Google Gemini for a cited answer, stores cacheable results in `query_cache`, and logs telemetry (`query_events`, `metrics_log`) in background tasks. Any document update, reprocess, or delete invalidates cached entries citing that document.
3. **Audit & Telemetry Logging:** Rejected tokens (HTTP 401), access-denied attempts (HTTP 403), and document uploads/updates/deletes are recorded in `audit_events` with actor attribution.
4. **Automated Weekly Digest & Daily Alerts:** `APScheduler` runs inside FastAPI on a configurable cron schedule (plus manual admin triggers). Pure Python/SQL aggregates the last 7 days vs. the previous 7 days across adoption, knowledge gaps, RAG quality (Faithfulness, Precision@K, error/citation rates with threshold alerts), cache efficiency, document health (most/least retrieved, 90-day staleness, OCR failures), and security. Gemini writes a 3–4 sentence executive summary and 2–3 recommendations using *only* the computed metrics (with a deterministic fallback), `matplotlib` renders trend charts, `ReportLab` builds the PDF alongside self-contained HTML, `job_runs` enforces per-week idempotency so reruns never duplicate emails/webhooks, and the Admin **Reports** UI displays past reports for inline HTML preview and PDF download.

### Concepts Implemented (All 7 Core Concepts — 0 Swaps Needed)

| # | Program Concept | Implementation in EKMS | Where It Lives in Code |
| --- | --- | --- | --- |
| 1 | **API endpoints** | FastAPI REST API with Pydantic validation & HTTP 400/401/403/404/413/500 handling | `backend/app/routers/` (`chat.py`, `documents.py`, `metrics.py`, `reports.py`) |
| 2 | **Database** | Supabase PostgreSQL with 12 ordered SQL migrations & Row-Level Security | `supabase/migrations/001`–`012` |
| 3 | **Authentication** | Supabase JWT middleware, `require_admin` / `require_upload_permission`, RBAC chunk filtering, & 401/403 audit log | `backend/app/middleware/auth.py`, `backend/app/services/audit_service.py` |
| 4 | **Background / cron jobs** | FastAPI `BackgroundTasks` (RAGAS + event logging) & `APScheduler` cron jobs with idempotent `job_runs` | `backend/app/services/scheduler_service.py`, `digest_job_service.py` |
| 5 | **Reporting — PDF & email** | Self-contained HTML + ReportLab PDF with matplotlib charts, plus SMTP/Resend email & Slack/Discord webhooks | `backend/app/services/report_generator.py`, `report_delivery_service.py` |
| 6 | **Caching logic** | Normalized + access-scoped `query_cache` with configurable TTL & document-level invalidation | `backend/app/services/cache_service.py` |
| 7 | **LLM integration** | Gemini RAG Q&A with citations + Gemini executive summary with strict JSON validation, fallback, & `query_events` cost log | `backend/app/services/rag_pipeline.py`, `report_generator.py`, `query_log_service.py` |

*(Additional capabilities: Hybrid RAG with citations, deterministic `pytest` suite with 58 tests, and React/Vite Admin Reports UI.)*

---

## 3. Steps to Run (Clean Machine)

1. **Database:** Run `supabase/migrations/001` through `012` in order in the Supabase SQL Editor.
2. **Environment:** Copy `backend/.env.example` to `backend/.env` and set `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_JWT_SECRET`, and `GEMINI_API_KEY` (leave `ENVIRONMENT=development` for instant demo login; SMTP/Resend/Webhook are optional). Create `frontend/.env` with `VITE_SUPABASE_URL` and `VITE_SUPABASE_ANON_KEY`.
3. **Start Backend & Seed Demo Data:**
   ```bash
   cd backend
   pip install -r requirements.txt
   python seed_demo.py
   uvicorn app.main:app --host 127.0.0.1 --port 8008 --reload
   ```
4. **Start Frontend:**
   ```bash
   cd frontend
   npm install
   npm run dev
   ```
5. **Run Automated Tests (no live keys required):**
   ```bash
   cd backend
   pytest
   ```
6. **5-Minute Demo Path:** Open `http://localhost:5173` → click **Instant Demo (Admin)** → open **Ask AI** and ask the same policy question twice (observe `cached` fast hit on the second request) → open **AI Metrics** (`/admin/metrics`) → open **Reports** (`/admin/reports`), click **Run Now** (or **Run Past Week**), preview the HTML report via **View**, and click **PDF** to download the generated digest.
