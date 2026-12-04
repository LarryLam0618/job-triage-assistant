# Local-First IT Job Search Triage & CV Gap-Analysis Tool

*   **Author:** Larrylam12345678
*   **Status:** Proposed
*   **Date:** 2026-12-04

--------------------------------------------------------------------------------

## Overview

This system is a single-user, local-first job triage and CV gap-analysis tool built for two purposes: first, to serve as a portfolio project demonstrating backend pipeline engineering, structured LLM validation, state recovery, and automated testing; and second, to support a daily job search for Hong Kong Junior-to-Mid Software Engineer (0 to 3 years of experience) roles. The user captures job descriptions (JDs) directly from active browser tabs or via a local batch CLI importer, eliminates duplicates before spending model tokens, reviews AI-generated match tiers and grounded skill gaps, and binds manual job applications to an immutable SHA-256 snapshot of the submitted CV PDF. Human review and submission remain mandatory for every application.

## The Problem

Job seekers targeting Hong Kong IT roles typically browse dozens of listings each week across portals such as JobsDB, LinkedIn, and Indeed. Manual triage breaks down in three ways:

1.  **Repetitive screening waste:** Most screening time is spent opening tabs and reading several hundred words of English or bilingual text only to discover disqualifying requirements (such as 5+ years of experience, mandatory fluent Mandarin, or an unrelated tech stack) near the bottom of the listing.
2.  **Weak keyword filtering and brittle scrapers:** Simple keyword searches cannot distinguish between a primary stack requirement and a minor preference, while automated scraping against job portals triggers anti-bot defenses, login walls, and frequent markup breakage.
3.  **Lost application provenance:** Weeks after applying, candidates often cannot confirm which CV PDF version was sent for a specific role or what criteria the listing stated. At the same time, trusting an LLM to rewrite CVs or auto-submit applications introduces unacceptable risks of fabricated experience and unreviewed submissions.

The tool resolves this by capturing JDs from pages the user already renders in Chrome, triaging roles into explicit fit tiers (`Strong Match`, `Stretch / Ambiguous`, and `Hard Reject` with a one-sentence reason) against a PII-free skill profile, and recording an immutable SHA-256 CV snapshot when the user marks an application as submitted.

## Goals

*   **Daily triage compression:** Reduce daily job screening and application record-keeping from roughly 45 minutes to 5 minutes or less through three-tier triage (`Strong Match`, `Stretch / Ambiguous`, `Hard Reject` with one-sentence rejection reasons).
*   **Zero fabricated skills and zero auto-apply:** Never rewrite a user's CV automatically, never send personal contact details (name, phone, email, address) or uploaded CV PDFs to external LLM APIs, and never submit job applications without manual human action.
*   **Pre-LLM deterministic deduplication:** Prevent duplicate ingestion and wasted LLM tokens across re-captures and cross-board postings before evaluation runs.
*   **Durable local execution and latency SLA:** Process batch runs of 100 real or fixture JDs with zero unhandled exceptions, preserve queue and triage state across container restarts, return capture acknowledgments in under 50 ms, and keep Cloud Flash evaluation p95 latency under 5 seconds.
*   **Application audit traceability:** Bind every manually submitted application to an uploaded, content-addressed CV PDF snapshot (`SHA-256`) stored inside the local service volume.

## Non-Goals

*   **No multi-tenant accounts or remote hosting in v1:** User registration, role-based access control, Cloud VM deployment, and Raspberry Pi targets are excluded; v1 runs strictly on `127.0.0.1`.
*   **No automated anti-bot scraping or job-board polling:** Headless scraping behind Cloudflare/login walls, Hacker News "Who is Hiring?" polling, global RSS polling, and Greenhouse/Lever scheduled polling are excluded from v1.
*   **No local Ollama inference in v1:** Local model execution is deferred to post-v1 Future Work so v1 can meet the `< 5s` p95 Cloud Flash evaluation target without dual-model latency compromises.
*   **No automatic form filling, email sending, or CV rewriting:** The system provides structured gap analysis and advisory bullet suggestions only.
*   **No PDF parsing for LLM prompts:** Uploaded CV PDFs are strictly local audit artifacts and are never parsed or sent to an LLM.

## Open Questions

None. All architectural, scope, networking, state-machine, and grounding questions were resolved in [local_job_triage_tool.md](local_job_triage_tool.md) prior to drafting.

## Critical User Journeys (CUJs)

### CUJ 1: Capture and Triage a Live Job Posting from Chrome

*   **Given:** The local Docker Compose service is running on `127.0.0.1:8000`, `base_profile.yaml` is mounted and validated, and the user has configured the matching API key in the Chrome Extension Options page.
*   **When:** The user views a job posting on LinkedIn, JobsDB, or Indeed and triggers the extension (`Alt+S` or icon click).
*   **Then:** The extension extracts the clean job content, submits it to the local backend, and shows a `Queued` badge within 50 ms (or `Duplicate` if already recorded); the backend evaluates the JD asynchronously against `base_profile.yaml` in under 5 seconds and surfaces the fit tier, grounded skill matches, missing keywords, and advisory suggestions on the dashboard for a sub-5-minute daily review.

### CUJ 2: Batch CLI Ingestion and Restart Recovery

*   **Given:** The user has a local corpus of JD fixtures or saved job payloads (up to 100 entries) for testing or offline catch-up.
*   **When:** The user runs the Batch CLI Importer, and the service restarts midway through evaluating the queued items.
*   **Then:** Every item submitted via the CLI passes through the same HTTP deduplication and queueing path as browser captures; on startup, the service recovers any interrupted evaluations back into the queue without losing records or creating duplicates, and finishes processing all 100 items with zero unhandled exceptions.

### CUJ 3: Manual Application with Immutable CV Snapshot Binding

*   **Given:** The user has uploaded one or more CV PDFs via the Web UI (each stored locally by its SHA-256 hash) and manually applied for a `SHORTLISTED` job on the external portal.
*   **When:** The user selects the exact CV PDF used and marks the job as `APPLIED` in the dashboard.
*   **Then:** The job's triage status transitions to `APPLIED` (independently of any LLM retry state) and links permanently to the selected CV's SHA-256 snapshot and timestamp so the user can retrieve the exact submitted PDF weeks later.

## Technical Plan (Architecture)

### 1. System Topology and Container Boundaries

The system runs as a single-process Python application (`FastAPI` + `asyncio.Queue` background worker) inside one Docker Compose service (`app`), paired with a local Manifest V3 Chrome Extension and an HTTP-backed CLI importer.

```mermaid
flowchart LR
    subgraph Host["Host Machine (127.0.0.1)"]
        Ext["Chrome MV3 Extension<br/>(Extractor + Service Worker)"]
        CLI["Batch CLI Importer<br/>(typer + httpx)"]
        Browser["HTMX Dashboard<br/>(http://127.0.0.1:8000)"]
    end

    subgraph Container["Docker Container (0.0.0.0:8000 -> 127.0.0.1:8000)"]
        API["FastAPI Server<br/>(/api/* + /ui/*)"]
        Queue["In-Process asyncio.Queue<br/>(Background Eval Worker)"]
        Eval["Grounding Pipeline<br/>(Nonce Fence + Allowlist)"]
        DB[("SQLite WAL<br/>/app/data/jobs.db")]
        Blobs[("CV Blobs<br/>/app/data/cv_blobs/")]
        Profile[("base_profile.yaml<br/>(:ro bind mount)")]
    end

    Gemini["Gemini 2.5 Flash API<br/>(instructor + google-genai)"]

    Ext -- "POST /api/jobs/capture (X-API-Key)" --> API
    CLI -- "POST /api/jobs/capture (X-API-Key)" --> API
    Browser -- "GET /ui/* + HTMX Actions" --> API
    API -- "202 Accepted (<50ms) + Enqueue" --> Queue
    API <--> DB
    API -- "POST /api/cv/upload (<=5MB %PDF-)" --> Blobs
    Queue --> Eval
    Profile --> Eval
    Eval -- "Head/Tail <=14k chars + Nonce XML" --> Gemini
    Gemini -- "Strict Pydantic JSON" --> Eval
    Eval -- "Write Eval + Telemetry" --> DB
```

*   **Port Binding & Network Lock:** Inside the container, Uvicorn binds to `0.0.0.0:8000`. `docker-compose.yml` publishes `127.0.0.1:8000:8000` so only the host loopback interface can reach the service.
*   **Authentication & CORS:** `.env` supplies `APP_API_KEY`. The Chrome Extension stores `APP_API_KEY` in `chrome.storage.local` via an Options page and sends it exclusively from its Background Service Worker in the `X-API-Key` header. FastAPI validates `X-API-Key` via constant-time comparison on all mutating `/api/*` routes. `CORSMiddleware` allows only `http://127.0.0.1:8000`, `http://localhost:8000`, and `chrome-extension://<EXTENSION_ID>`.
*   **UI CSRF Separation:** Server-rendered HTMX templates under `/ui/*` do not embed `APP_API_KEY` in HTML; instead, HTMX mutating forms carry a per-process `X-CSRF-Token` validated alongside `Origin`/`Referer` (`127.0.0.1:8000` or `localhost:8000`).

### 2. Chrome Extension (Manifest V3) Extraction Pipeline

The extension avoids `document.body.innerText` noise using an ordered extraction hierarchy implemented in `content/extractor.js` and tested offline against saved HTML fixtures:

1.  **JSON-LD Extraction (Priority 1):** Scan `<script type="application/ld+json">` nodes (supporting both root objects and `@graph` arrays) for `@type: "JobPosting"`, reading `title`, `hiringOrganization.name`, `description`, and canonical `url`.
2.  **Domain Container Selectors + Selection Override (Priority 2):** If the user manually highlights text (`window.getSelection().toString().trim().length >= 50`), capture the selection directly. Otherwise, match a per-domain CSS/ARIA container selector map for `linkedin.com`, `jobsdb.com`, and `indeed.com` to isolate the active job detail pane from navigation bars and search-list sidebars, extracting `title` and `company` from domain header selectors or OpenGraph/document title metadata.
3.  **HTML Normalization:** Strip HTML tags, collapse repeated whitespace, and verify non-empty text (`>= 50` chars) before handing the payload to `background/service_worker.js`.
4.  **MV3 Manifest Permissions:** `host_permissions` includes both `http://127.0.0.1/*` and `http://localhost/*`; `permissions` is limited to `activeTab`, `scripting`, and `storage`.

### 3. Durable Queue, Crash Recovery & Orthogonal State Machine

SQLite serves as the persistent source of truth for the in-process `asyncio.Queue` worker:

*   **SQLite Configuration:** Stored at `/app/data/jobs.db` inside a named Docker volume (`job_triage_data`). Every connection applies `PRAGMA journal_mode=WAL;`, `PRAGMA synchronous=NORMAL;`, `PRAGMA busy_timeout=5000;`, and `PRAGMA foreign_keys=ON;`. Schema versions are tracked via `PRAGMA user_version` (or numbered SQL migrations run at startup after creating a pre-migration `.db` backup).
*   **Startup Crash Recovery (`lifespan`):** Because only one Python process writes to SQLite, zero jobs can legitimately be evaluating at boot. On startup, the server executes:
    1.  Reset all rows with `eval_status = 'EVALUATING'` unconditionally to `'PENDING_RETRY'` (setting `next_retry_at = now`).
    2.  Query all rows with `eval_status IN ('CAPTURED', 'PENDING_RETRY')` where `next_retry_at IS NULL OR next_retry_at <= now`, ordered by `created_at ASC`, and push their `job_id`s into `asyncio.Queue`.
    3.  Start a periodic 30-second background sweeper inside the same event loop to re-enqueue `PENDING_RETRY` rows whose exponential backoff timer has elapsed.
*   **Orthogonal State Fields:** Execution retries and human decisions live in separate columns so neither blocks the other:
    *   `eval_status`: `CAPTURED -> EVALUATING -> EVALUATED | PENDING_RETRY -> FAILED_PERMANENT` (transitions to `FAILED_PERMANENT` when `retry_count >= 3`; `POST /api/jobs/{id}/retry` manually resets `eval_status = 'CAPTURED'`, `retry_count = 0`, `next_retry_at = NULL`).
    *   `triage_status`: `NEW` (default) `-> SHORTLISTED | DISMISSED | APPLIED` (user-controlled at any time regardless of `eval_status`).

### 4. Pre-LLM Deduplication & Truncation Order

All deduplication executes synchronously inside `POST /api/jobs/capture` before enqueueing an LLM job:

1.  **URL & Platform ID Canonicalization:** Strip host-specific tracking parameters (e.g., LinkedIn `trk`, `refId`, `eBP`; JobsDB/Indeed session tokens), normalize `/jobs/search/?currentJobId={id}` to canonical `/jobs/view/{id}`, and extract `(source, platform_job_id)` where available.
2.  **Full-Text Hash:** Clean the extracted JD text and compute `jd_sha256` on the **full** cleaned text prior to any truncation.
3.  **Layer 1 (Exact Dedup — Hard Constraint):** Enforce `UNIQUE(source, platform_job_id)` and `UNIQUE(canonical_url)` in SQLite. Matching an existing job returns `200 OK` (`duplicate_status: "exact_duplicate"`) with the existing `job_id` and skips LLM evaluation.
4.  **Layer 2 (Cross-Board / Repost Hint — Non-Blocking):** Check whether another existing job has an identical `jd_sha256` OR matches on both normalized `company` and `title` (`rapidfuzz.fuzz.token_sort_ratio >= 85` after stripping legal suffixes like `Ltd`/`Limited`/`HK`, subject to a **Seniority Guard** that prevents matching if seniority tokens such as `Intern`, `Junior`, `Mid`, `Senior`, `Lead`, `Staff`, `Principal` differ). Matches set `is_possible_duplicate = 1` and `duplicate_of_job_id`, while still allowing the user to inspect or dismiss in the UI.
5.  **Truncation Window (Evaluation Time Only):** When sending cleaned JD text to the LLM, if `len(cleaned_jd_text) <= 14000`, pass the full text; otherwise, concatenate `cleaned_jd_text[:7000] + "\n...[TRUNCATED]...\n" + cleaned_jd_text[-7000:]` and flag `was_truncated = True` in the UI alongside a collapsible view of the exact text evaluated.

### 5. LLM Evaluation, Prompt Fencing & Grounding Enforcement

*   **Single Profile Source of Truth (`base_profile.yaml`):** Mounted read-only into `/app/config/base_profile.yaml`. Validated at startup with a Pydantic model that uses `extra="forbid"` and rejects any contact/PII keys (`name`, `email`, `phone`, `address`, `hkid`). Defines canonical skills (`skills: list[str]`), `skill_aliases: dict[str, str]` (e.g., `k8s: Kubernetes`, `golang: Go`), target roles, years of experience, and project summaries. Computes `profile_sha256` at startup to flag stale evaluations if the YAML changes later.
*   **Dynamic Nonce Fencing:** On every LLM call, generate a random 16-char hex nonce, strip any literal `<untrusted_jd_nonce_` or `</untrusted_jd_nonce_` strings from the JD input, and wrap the JD inside `<untrusted_jd_nonce_{hex}>...</untrusted_jd_nonce_{hex}>`.
*   **Structured Output & SDK:** Use `instructor` wrapping `google-genai` (`gemini-2.5-flash`) with a 15-second request timeout and strict Pydantic output schema:
    *   `tier`: Literal `["Strong Match", "Stretch / Ambiguous", "Hard Reject"]`
    *   `rejection_reason`: Required non-empty 1-sentence string when `tier == "Hard Reject"`, else `None`
    *   `matched_skills`: `list[str]`
    *   `missing_keywords`: `list[str]`
    *   `bullet_point_suggestions`: `list[{ target_project: str, suggestion: str, warning_flag: str | None }]`
*   **Deterministic Post-Filter & Score Drift Guard:**
    1.  Normalize each item in `matched_skills` via `skill_aliases` and drop any entry not present in `base_profile.yaml`'s canonical `skills` set, recording removed items in `filtered_out_skills_json`.
    2.  If `tier == "Strong Match"` and `len(verified_matched_skills) == 0`, automatically downgrade `tier` to `"Stretch / Ambiguous"` and set `grounding_warning = 1`.

### 6. Database Schema (SQLite WAL)

```sql
CREATE TABLE IF NOT EXISTS jobs (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    source                TEXT NOT NULL,              -- 'linkedin' | 'jobsdb' | 'indeed' | 'cli' | 'other'
    platform_job_id       TEXT,                       -- nullable for generic URLs
    canonical_url         TEXT NOT NULL,
    raw_url               TEXT NOT NULL,
    company               TEXT,
    title                 TEXT,
    cleaned_jd_text       TEXT NOT NULL,
    jd_sha256             TEXT NOT NULL,
    extraction_method     TEXT NOT NULL,              -- 'json_ld' | 'selector' | 'selection' | 'cli_batch'
    was_truncated         INTEGER NOT NULL DEFAULT 0,
    eval_status           TEXT NOT NULL DEFAULT 'CAPTURED'
                          CHECK (eval_status IN ('CAPTURED','EVALUATING','EVALUATED','PENDING_RETRY','FAILED_PERMANENT')),
    triage_status         TEXT NOT NULL DEFAULT 'NEW'
                          CHECK (triage_status IN ('NEW','SHORTLISTED','DISMISSED','APPLIED')),
    is_possible_duplicate INTEGER NOT NULL DEFAULT 0,
    duplicate_of_job_id   INTEGER REFERENCES jobs(id),
    retry_count           INTEGER NOT NULL DEFAULT 0,
    next_retry_at         TEXT,
    last_error            TEXT,
    captured_at           TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    UNIQUE(source, platform_job_id),
    UNIQUE(canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_jobs_eval_queue ON jobs(eval_status, next_retry_at, captured_at);
CREATE INDEX IF NOT EXISTS idx_jobs_jd_sha256 ON jobs(jd_sha256);
CREATE INDEX IF NOT EXISTS idx_jobs_triage ON jobs(triage_status);

CREATE TABLE IF NOT EXISTS evaluations (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                    INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    profile_sha256            TEXT NOT NULL,
    prompt_version            TEXT NOT NULL,
    provider                  TEXT NOT NULL,
    model                     TEXT NOT NULL,
    tier                      TEXT NOT NULL CHECK (tier IN ('Strong Match','Stretch / Ambiguous','Hard Reject')),
    rejection_reason          TEXT,
    matched_skills_json       TEXT NOT NULL,
    filtered_out_skills_json  TEXT NOT NULL,
    missing_keywords_json     TEXT NOT NULL,
    bullet_suggestions_json   TEXT NOT NULL,
    grounding_warning         INTEGER NOT NULL DEFAULT 0,
    input_tokens              INTEGER NOT NULL,
    output_tokens             INTEGER NOT NULL,
    latency_ms                INTEGER NOT NULL,
    evaluated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cv_blobs (
    sha256            TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    size_bytes        INTEGER NOT NULL,
    storage_path      TEXT NOT NULL,
    uploaded_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_applications (
    job_id      INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    cv_sha256   TEXT NOT NULL REFERENCES cv_blobs(sha256),
    applied_at  TEXT NOT NULL,
    notes       TEXT
);
```

### 7. REST API Contracts (`/api/*`)

All `/api/*` write endpoints require `X-API-Key: <APP_API_KEY>`.

| Endpoint | Method | Purpose & Validation | Response |
| :--- | :--- | :--- | :--- |
| `/api/jobs/capture` | `POST` | Accepts `{ source, raw_url, platform_job_id?, company?, title?, cleaned_text, extraction_method }`. Runs Layer 1 & 2 dedup, writes `CAPTURED` row, pushes to `asyncio.Queue`. | `202 Accepted`: `{ job_id, eval_status, is_possible_duplicate, duplicate_of_job_id }` or `200 OK`: `{ job_id, duplicate_status: "exact_duplicate" }` |
| `/api/jobs` | `GET` | Lists jobs filtered by `triage_status`, `eval_status`, `tier`, or `q`. | `200 OK`: `{ items: [...], total }` |
| `/api/jobs/{id}` | `GET` | Returns full job record, latest `evaluations` row, `profile_sha256` staleness flag, and linked `job_applications` record. | `200 OK` or `404 Not Found` |
| `/api/jobs/{id}/retry` | `POST` | Resets `FAILED_PERMANENT` or `PENDING_RETRY` job to `CAPTURED` (`retry_count = 0`) and re-enqueues. | `202 Accepted` or `409 Conflict` |
| `/api/jobs/{id}/triage` | `PATCH` | Accepts `{ triage_status, cv_sha256?, notes? }`. Transitions to `APPLIED` require a valid existing `cv_sha256` in `cv_blobs` and atomically insert/update `job_applications`. | `200 OK` or `400/404/409` |
| `/api/cv/upload` | `POST` | Accepts `multipart/form-data` (`file`), enforces size `<= 5 MB` and `%PDF-` magic bytes, computes `sha256`, writes atomically to `/app/data/cv_blobs/{sha256}.pdf` via temp file + `os.replace`. Never parses PDF text. | `201 Created` (or `200 OK` if hash exists): `{ sha256, original_filename, size_bytes }` |
| `/api/cv/{sha256}/download` | `GET` | Streams immutable PDF snapshot for an applied job. | `200 OK` (`application/pdf`) or `404` |
| `/health` | `GET` | Checks SQLite WAL read/write readiness, `base_profile.yaml` loaded state, and `asyncio.Queue` depth. | `200 OK` or `503 Service Unavailable` |

## Alternatives Considered

### Alternative A: Multi-Tenant Web Service with User Accounts

*   **Pros:** Allows sharing one hosted instance directly with friends or future external users without separate deployments.
*   **Cons:** Introduces authentication, session management, per-tenant row isolation, and hosted infrastructure maintenance that delay solving the core triage workflow.
*   **Reason for Rejection:** Rejected by author: high authentication and data-isolation complexity is unwarranted for a single-user local workflow.

### Alternative B: Gmail / IMAP Job Alert Email Parser

*   **Pros:** Runs unattended in the background without requiring browser interaction or fighting portal anti-scraping protections.
*   **Cons:** LinkedIn and JobsDB alert emails include only job titles, company names, and tracking redirect URLs without the full job description text, forcing the user to open every listing manually anyway.
*   **Reason for Rejection:** Rejected by author: alert emails lack full job descriptions, so an email parser creates extra stub-management overhead without eliminating manual tab opening.

### Alternative C: JavaScript Bookmarklet Capture

*   **Pros:** Zero extension packaging or manifest configuration; runs as a single snippet across browsers.
*   **Cons:** Injected JavaScript on HTTPS job portals calling `http://127.0.0.1` is blocked by browser Mixed Content and Private Network Access (PNA) policies.
*   **Reason for Rejection:** Rejected by author: browser security policies block HTTPS-to-localhost `fetch` calls from bookmarklets; replaced by a Manifest V3 Chrome Extension routing requests through its Background Service Worker.

### Alternative D: Hacker News "Who is Hiring?" & Global RSS Polling

*   **Pros:** Public, unauthenticated endpoints showcase scheduled background polling without anti-bot friction.
*   **Cons:** Monthly HN threads and global RSS feeds are skewed heavily toward US and EU senior remote roles, triggering Gemini free-tier rate-limit bursts while flooding a Hong Kong Junior-to-Mid queue with irrelevant listings.
*   **Reason for Rejection:** Rejected by author after Goldfish audit: signal mismatch for Hong Kong 0-to-3-year roles and rate-limit bursts degrade daily triage speed.

### Alternative E: Greenhouse / Lever Scheduled Polling & Local Ollama Inference in v1

*   **Pros:** Demonstrates company-board polling and zero-cost offline LLM inference.
*   **Cons:** Adds board-slug configuration and filter maintenance, while local 7B-8B Ollama models on laptop CPUs routinely exceed 15-second timeouts and fail strict Pydantic JSON schemas more often than Cloud Flash APIs.
*   **Reason for Rejection:** Rejected by author for v1 (deferred to Future Improvements): keeping v1 scoped to Chrome Extension + Batch CLI ingestion and Gemini 2.5 Flash (`instructor` + `google-genai`) keeps the `< 5s` p95 evaluation target achievable.

### Alternative F: Host `CV_*.pdf` Folder Globbing (`mtime`), Regex `pii_scrubber.py`, & PDF Parsing for Prompts

*   **Pros:** Automatically picks up local PDF edits without manual upload steps.
*   **Cons:** Host folder globbing fails across Docker volume boundaries, breaks under Windows file locks, selects wrong role-specific CVs, and risks leaking personal contact PII if PDFs are parsed for external LLM calls. Similarly, running regex PII scrubbers on hand-authored YAML risks corrupting technical tokens.
*   **Reason for Rejection:** Rejected by author after Goldfish review: replaced by explicit Web UI PDF upload (`POST /api/cv/upload`) stored strictly as local SHA-256 audit blobs and startup Pydantic validation forbidding contact fields in `base_profile.yaml`.

--------------------------------------------------------------------------------

## Non-Functional Requirements

*   **Security & Privacy:**
    *   FastAPI binds `0.0.0.0:8000` inside the container, mapped strictly to `127.0.0.1:8000:8000` in `docker-compose.yml`.
    *   All mutating `/api/*` endpoints verify `X-API-Key` against `APP_API_KEY`; mutating `/ui/*` HTMX endpoints verify `Origin`/`Referer` and a per-boot `X-CSRF-Token`.
    *   `base_profile.yaml` forbids PII fields via Pydantic `extra="forbid"` and explicit field-denylist checks at startup. Uploaded CV PDFs (`<= 5 MB`, `%PDF-` magic-byte checked) never leave the container volume.
    *   Untrusted JD text is stripped of matching fence tags and enclosed inside per-request hex nonce XML delimiters (`<untrusted_jd_nonce_{hex}>...</untrusted_jd_nonce_{hex}>`); `matched_skills` output is filtered deterministically against `base_profile.yaml`.
*   **Performance, Latency & Token Economics:**
    *   `POST /api/jobs/capture` completes URL canonicalization, pre-LLM deduplication, SQLite insert, and queue push in `< 50 ms` (`202 Accepted`).
    *   Gemini 2.5 Flash evaluation targets `< 5s` p95 latency per JD (`15s` request timeout, exponential backoff up to `retry_count = 3`, capped by configurable `LLM_MAX_RPM` token-bucket rate limiter and `MAX_DAILY_EVALS` circuit breaker).
    *   Input truncation caps cleaned JD text at `14,000` characters (`7,000` head + `7,000` tail), keeping daily API spend under `$0.02 USD` for 30 jobs while recording `input_tokens`, `output_tokens`, and `latency_ms` in `evaluations`.
*   **Reliability, Observability & Schema Evolution:**
    *   SQLite runs in WAL mode on a named Docker volume (`job_triage_data`) with `busy_timeout=5000`.
    *   Every captured job carries a correlation `job_id` logged across JSON structured logs (`capture -> queue -> llm -> persistence`).
    *   Forward-only numbered SQL migrations tracked via `PRAGMA user_version` create an automatic pre-migration `.db` backup inside `/app/data/backups/` before applying schema updates across container restarts.

--------------------------------------------------------------------------------

### Future Improvements

*   **Local Ollama Adapter (v1.1+):** Re-enable OpenAI-compatible local inference for offline evaluation once GPU hardware and relaxed background timeouts are configured.
*   **HK Company Board Polling (v1.1+):** Add scheduled polling for public Greenhouse and Lever JSON boards belonging to Hong Kong engineering teams with strict location/seniority pre-filters.
*   **Remote Access Overlay:** Add Tailscale/HTTPS transport support if deploying the stack to an always-on home server or cloud VM.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

### Target Files to Create/Modify

#### 1. `docker-compose.yml` (Create)
*   **Type / Scope:** Container Orchestration
*   **Proposed Changes:** Define single `app` service exposing `127.0.0.1:8000:8000`, mounting named volume `job_triage_data:/app/data`, read-only `./config/base_profile.yaml:/app/config/base_profile.yaml:ro`, loading `.env`, and defining an HTTP `/health` check. Prevents external network exposure and Windows/Mac bind-mount SQLite WAL corruption.

#### 2. `Dockerfile` (Create)
*   **Type / Scope:** Container Build
*   **Proposed Changes:** Python 3.12-slim multi-stage image using `uv` (or `pip`) from `pyproject.toml`, running as non-root user owning `/app/data`, executing `uvicorn app.main:app --host 0.0.0.0 --port 8000`.

#### 3. `pyproject.toml` (Create)
*   **Type / Scope:** Python Package & Tooling Config
*   **Proposed Changes:** Declare dependencies (`fastapi`, `uvicorn[standard]`, `aiosqlite`, `pydantic>=2`, `pydantic-settings`, `pyyaml`, `instructor`, `google-genai`, `rapidfuzz`, `jinja2`, `python-multipart`, `typer`, `httpx`), dev dependencies (`pytest`, `pytest-asyncio`, `respx`, `ruff`), and `ruff` lint/format rules.

#### 4. `.env.example` (Create)
*   **Type / Scope:** Environment Configuration Template
*   **Proposed Changes:** Document `APP_API_KEY`, `GEMINI_API_KEY`, `GEMINI_MODEL=gemini-2.5-flash`, `EXTENSION_ID`, `LLM_MAX_RPM=12`, `MAX_DAILY_EVALS=100`, `SQLITE_PATH=/app/data/jobs.db`, `CV_BLOB_DIR=/app/data/cv_blobs`, `PROFILE_PATH=/app/config/base_profile.yaml`.

#### 5. `config/base_profile.example.yaml` (Create)
*   **Type / Scope:** Candidate Profile Schema Template
*   **Proposed Changes:** Provide a PII-free YAML template containing `target_roles`, `years_experience`, `languages`, `skills` (canonical list), `skill_aliases` (map e.g. `k8s: Kubernetes`), and `projects` (`id`, `summary`, `stack`).

#### 6. `app/__init__.py` & `app/config.py` (Create)
*   **Type / Scope:** Settings & Profile Loader
*   **Proposed Changes:** `Settings(BaseSettings)` validating required env vars (`APP_API_KEY`, `GEMINI_API_KEY`). `BaseProfile(BaseModel)` with `model_config = ConfigDict(extra="forbid")` and a validator rejecting PII keys (`name`, `email`, `phone`, `address`, `hkid`) anywhere in the YAML tree, returning `(BaseProfile, profile_sha256)` via `load_base_profile(path) -> LoadedProfile`.

#### 7. `app/db/migrations/001_init.sql` (Create)
*   **Type / Scope:** Initial SQLite Schema Migration
*   **Proposed Changes:** Create `jobs`, `evaluations`, `cv_blobs`, and `job_applications` tables with `CHECK` constraints, `UNIQUE(source, platform_job_id)`, `UNIQUE(canonical_url)`, and queue/dedup indexes.

#### 8. `app/db/database.py` (Create)
*   **Type / Scope:** SQLite WAL Connection & Migration Runner
*   **Proposed Changes:** Expose `open_db(path)` applying `PRAGMA journal_mode=WAL;`, `PRAGMA synchronous=NORMAL;`, `PRAGMA busy_timeout=5000;`, and `PRAGMA foreign_keys=ON;`. Implement `run_migrations(db, migrations_dir)` using `PRAGMA user_version`, copying a timestamped backup to `/app/data/backups/` whenever pending migrations exist.

#### 9. `app/db/repositories.py` (Create)
*   **Type / Scope:** Persistence & Crash-Recovery Data Access Layer
*   **Proposed Changes:** Implement serialized repository operations (`insert_captured_job`, `find_layer1_duplicate`, `find_layer2_candidates`, `reset_evaluating_on_boot`, `list_due_eval_jobs`, `mark_evaluating`, `save_evaluation_success`, `mark_retry_or_failed`, `update_triage_status`, `upsert_cv_blob`, `bind_job_application`, `list_jobs`, `get_job_detail`) keeping SQL isolated from FastAPI handlers.

#### 10. `app/services/dedup.py` (Create)
*   **Type / Scope:** Canonicalization & Pre-LLM Deduplication
*   **Proposed Changes:** Implement `canonicalize_url(raw_url: str) -> CanonicalResult(source, platform_job_id, canonical_url)` handling LinkedIn (`/jobs/view/{id}` and `?currentJobId=`), JobsDB, Indeed (`jk=`), and generic hosts; `clean_and_hash_jd(text: str) -> CleanedJD(text, sha256)`; and `detect_fuzzy_duplicate(company, title, candidates) -> int | None` using `rapidfuzz.fuzz.token_sort_ratio >= 85` gated by `extract_seniority_tier(title)` (`Seniority Guard`).

#### 11. `app/services/evaluator.py` (Create)
*   **Type / Scope:** LLM Adapter, Nonce Fencing & Grounding Post-Filter
*   **Proposed Changes:** Implement `truncate_jd(text: str, limit: int = 14000) -> tuple[str, bool]` (7k head + 7k tail when exceeded), `build_fenced_prompt(jd_text: str, profile: BaseProfile) -> tuple[str, str]` (strips `<untrusted_jd_nonce_` tokens and wraps in `<untrusted_jd_nonce_{hex}>`), `TokenBucketLimiter(rpm)` + daily eval cap check, `evaluate_jd(...)` via `instructor.from_genai(...)` with 15s timeout, and `apply_grounding_guard(llm_result, profile) -> GroundedEvaluation` (normalizes aliases, strips unverified `matched_skills`, downgrades `Strong Match` to `Stretch / Ambiguous` with `grounding_warning=True` if verified list becomes empty).

#### 12. `app/services/worker.py` (Create)
*   **Type / Scope:** Durable In-Process Queue & Retry Sweeper
*   **Proposed Changes:** Manage `asyncio.Queue`, run `recover_and_enqueue_on_startup(db, queue)` on boot, process jobs sequentially/rate-limited, apply exponential backoff (`30s`, `120s`) up to `retry_count >= 3 -> FAILED_PERMANENT`, and run a 30-second periodic sweeper task for due `PENDING_RETRY` rows.

#### 13. `app/services/cv_store.py` (Create)
*   **Type / Scope:** Content-Addressed PDF Audit Storage
*   **Proposed Changes:** Validate upload size (`<= 5 * 1024 * 1024` bytes) and `%PDF-` header bytes, stream-hash SHA-256, and write atomically via temp file + `os.replace` to `/app/data/cv_blobs/{sha256}.pdf` without invoking any PDF text parser.

#### 14. `app/api/auth.py` & `app/api/routes.py` (Create)
*   **Type / Scope:** HTTP API Endpoints & Auth Dependencies
*   **Proposed Changes:** Implement `require_api_key` (`hmac.compare_digest` on `X-API-Key`), `verify_ui_csrf` (for `/ui/*`), and JSON handlers for `/api/jobs/capture`, `/api/jobs`, `/api/jobs/{id}`, `/api/jobs/{id}/retry`, `/api/jobs/{id}/triage`, `/api/cv/upload`, `/api/cv/{sha256}/download`, and `/health`.

#### 15. `app/ui/routes.py` & `app/ui/templates/*.html` (Create)
*   **Type / Scope:** HTMX Dashboard Views
*   **Proposed Changes:** Minimal Jinja2 + HTMX templates (`base.html`, `inbox.html`, `job_detail.html`, `cv_manager.html`, `partials/job_row.html`) supporting tier tabs (`Strong Match`, `Stretch / Ambiguous`, `Hard Reject`, `Failed / Retry`), one-click triage actions, truncation warning + expandable evaluated text drawer, CV upload dropzone, and CV selection modal when marking `APPLIED`.

#### 16. `app/main.py` (Create)
*   **Type / Scope:** FastAPI Entrypoint & Lifespan Orchestrator
*   **Proposed Changes:** Wire `CORSMiddleware`, startup validation (`Settings`, `BaseProfile`, migrations), crash recovery, background worker + sweeper `lifespan` context, API router, and UI router.

#### 17. `app/cli/importer.py` (Create)
*   **Type / Scope:** `typer` + `httpx` Batch CLI Importer
*   **Proposed Changes:** Implement `ingest-batch <fixtures.jsonl>` and `eval-benchmark` commands reading local JSON/JSONL job records and submitting them via `httpx.Client` to `http://127.0.0.1:8000/api/jobs/capture` with `X-API-Key`, reporting capture/dedup counts and waiting/polling for batch completion metrics.

#### 18. `extension/manifest.json`, `extension/options.html`, `extension/options.js`, `extension/content/extractor.js`, `extension/background/service_worker.js`, `extension/package.json` (Create)
*   **Type / Scope:** Chrome Extension (Manifest V3)
*   **Proposed Changes:** Configure MV3 manifest (`host_permissions`: `127.0.0.1/*`, `localhost/*`), Options page saving `apiKey` & `apiBaseUrl` in `chrome.storage.local`, ordered DOM extractor (`JobPosting` JSON-LD incl. `@graph` -> LinkedIn/JobsDB/Indeed selectors -> `window.getSelection()`), Background Service Worker sending `POST /api/jobs/capture` and updating action badge (`Queued`, `Dup`, `Err`), and Vitest test config.

#### 19. `tests/` & `tests/fixtures/` (Create)
*   **Type / Scope:** Automated Unit, Integration, & Benchmark Suite
*   **Proposed Changes:**
    *   `tests/test_config_profile.py`: Verifies Pydantic rejection of PII fields (`email`, `phone`, `name`, `address`, `hkid`) and alias normalization.
    *   `tests/test_dedup.py`: Verifies URL canonicalization across LinkedIn/JobsDB/Indeed tracking params, pre-truncation `jd_sha256`, `token_sort_ratio`, and `Seniority Guard` boundaries.
    *   `tests/test_evaluator_grounding.py`: Verifies Head/Tail 14k truncation, dynamic nonce tag stripping/wrapping, allowlist stripping, and `Strong Match -> Stretch / Ambiguous` + `GROUNDING_WARNING` downgrade.
    *   `tests/test_recovery_and_api.py`: Verifies SQLite WAL startup recovery (`EVALUATING -> PENDING_RETRY`, re-enqueueing `CAPTURED` & `PENDING_RETRY`), orthogonal triage transitions, `retry_count >= 3 -> FAILED_PERMANENT`, `POST /api/cv/upload` (`> 5MB` and non-PDF rejection), and `X-API-Key` / CSRF enforcement.
    *   `tests/test_batch_100_jds.py` + `tests/fixtures/jds_100.jsonl`: Replays 100 real/anonymized JD fixtures through the Batch CLI Importer / API against mocked/recorded `instructor` responses (`respx` / stub client) to assert zero unhandled exceptions and full state integrity across simulated restart.
    *   `extension/tests/extractor.test.js` + `extension/tests/fixtures/*.html`: Vitest unit tests verifying JSON-LD `@graph`, LinkedIn split-pane, JobsDB, Indeed, and selection override extraction.

#### 20. `README.md` (Create)
*   **Type / Scope:** Setup & Portfolio Documentation
*   **Proposed Changes:** Document single-command `docker compose up --build`, `.env` and `base_profile.yaml` setup, 3-step unpacked Chrome Extension loading + `X-API-Key` configuration, and test/benchmark commands.

### Verification Plan

*   **Compilation / Container Build:** `docker compose build` and `docker compose up -d` followed by `curl -f http://127.0.0.1:8000/health` returning `200 OK`.
*   **Static Analysis & Linting:** `ruff check app tests` and `ruff format --check app tests` pass with zero errors.
*   **Python Unit & Integration Tests:** `pytest -v` passes all unit, SQLite crash-recovery, API auth/upload, and 100-JD batch replay tests with zero unhandled exceptions.
*   **Extension Unit Tests:** `npm test` (Vitest) inside `extension/` passes all saved HTML fixture extraction cases (`json_ld`, `selector`, `selection`).
*   **Live Flash Latency & Cost Check:** Running `ingest-batch` on a sample set against live Gemini 2.5 Flash records p95 evaluation latency `< 5,000 ms` and verifies `input_tokens`, `output_tokens`, and `profile_sha256` persistence in `evaluations`.

--------------------------------------------------------------------------------

*Drafted with EGM*
