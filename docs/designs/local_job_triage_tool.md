# Local-First IT Job Search Triage & CV Gap-Analysis Tool

* **Author:** Larrylam12345678
* **Date:** 2026-12-04

## Overview

This project is a single-user, local-first job triage and CV gap-analysis tool designed first as a backend and AI engineering portfolio project, and second as a daily workflow aid for Hong Kong Junior-to-Mid Software Engineer (0 to 3 years of experience) roles. The system captures job descriptions (JDs) from a Manifest V3 Chrome Extension (extracting structured JSON-LD metadata or targeted DOM containers) and a Batch CLI Importer over HTTP, deduplicates entries deterministically before invoking an LLM, evaluates fit asynchronously via Gemini 2.5 Flash (`instructor` + `google-genai`) against a PII-free `base_profile.yaml`, and links manual applications to immutable SHA-256 CV PDF snapshots stored inside a local Docker volume. Daily triage is designed to take 5 minutes or less, with human review mandatory before any application is submitted.

## Analysis

Seven Goldfish lenses (`egm-design`, `egm-codebase-details`, `egm-zoom-out`, `egm-comprehension`, `egm-implementation-readiness`, `egm-structural`, `egm-inventive-catalyst`) audited the initial concept, and three lenses (`egm-design`, `egm-implementation-readiness`, `egm-zoom-out`) re-verified the revised v2 architecture. All identified structural blockers and implementation ambiguities have been resolved and locked:

### 1. Extraction Quality vs. Token Limits
* **Contradiction:** Capturing raw `document.body.innerText` pulls navigation chrome, cookie banners, logged-in user headers, and sidebar job cards ahead of the JD body, causing short prefix slices to drop core requirements while sending UI noise to the model.
* **Pattern & Resolution:** The Chrome Extension MV3 Extractor follows a strict hierarchy: (1) parse `<script type="application/ld+json">` (`@type: JobPosting`, including `@graph` arrays), (2) fall back to per-domain content selectors (LinkedIn, JobsDB, Indeed) or `window.getSelection()` manual highlight override, and (3) strip HTML tags. The backend computes `jd_sha256` on the full cleaned text before truncation, and truncates only when text exceeds 14,000 characters using a Head 7,000 + Tail 7,000 window to preserve both role overview and bottom-of-page requirements.
* **Trade-off:** Authenticated split-pane views without JSON-LD require maintaining fixture-tested domain selectors for three portals.

### 2. Durable Single-Process Queue & Orthogonal State Machine
* **Contradiction:** Combining execution retries and human triage into one 8-state enum creates invalid transitions (such as dismissing a failed job), while an ephemeral `asyncio.Queue` strands `CAPTURED` and `PENDING_RETRY` jobs on restart if recovery only checks `EVALUATING > 60s`.
* **Pattern & Resolution:** Run FastAPI and the `asyncio.Queue` worker in a single Python process backed by SQLite WAL (`PRAGMA journal_mode=WAL; busy_timeout=5000`) on a named Docker volume. On `lifespan` startup, reset all `EVALUATING` rows unconditionally to `PENDING_RETRY` and re-enqueue all `CAPTURED` and due `PENDING_RETRY` (`next_retry_at <= now`) rows ordered by `created_at ASC`. Split job state into two orthogonal fields:
  * `eval_status`: `CAPTURED -> EVALUATING -> EVALUATED | PENDING_RETRY -> FAILED_PERMANENT` (max `retry_count >= 3`; manual `POST /api/jobs/{id}/retry` resets to `CAPTURED`).
  * `triage_status`: `NEW -> SHORTLISTED | DISMISSED | APPLIED` (independently editable regardless of `eval_status`).
* **Trade-off:** Async evaluation (`202 Accepted` in `< 50 ms`) means the UI polls or refreshes briefly while Cloud Flash inference completes (`< 5s` p95 target).

### 3. Local Networking, Auth & Single Source of Truth
* **Contradiction:** Binding Uvicorn to `127.0.0.1` inside a Docker container blocks host browser traffic, unauthenticated local ports allow cross-site request forgery (CSRF) quota burn, and maintaining both `POST /api/cv/upload` and `base_profile.yaml` risks PII leaks if PDFs are parsed for prompts.
* **Pattern & Resolution:** Bind Uvicorn to `0.0.0.0:8000` inside the container while locking `docker-compose.yml` port mapping to `127.0.0.1:8000:8000`. Require `X-API-Key` (loaded from `.env` as `APP_API_KEY` and saved in `chrome.storage.local` via an Extension Options page) on all write endpoints, restrict `CORSMiddleware` to `http://127.0.0.1:8000`, `http://localhost:8000`, and `chrome-extension://<EXTENSION_ID>`, route all Extension HTTP calls through the MV3 Background Service Worker, and route the Batch CLI Importer through `httpx` `POST /api/jobs/capture`. Treat read-only `base_profile.yaml` (validated by Pydantic at startup with email/phone fields forbidden) as the sole LLM input, and keep uploaded CV PDFs (`POST /api/cv/upload`, `<= 5 MB`, `%PDF-` magic-byte verified) strictly unparsed inside the Docker volume as audit blobs.
* **Trade-off:** Requires one-time `APP_API_KEY` entry in Extension Options and manual maintenance of `base_profile.yaml`.

### 4. Pre-LLM Deduplication, Dynamic Prompt Fencing & Grounding
* **Contradiction:** Post-LLM deduplication wastes API tokens, static `<untrusted_jd>` XML delimiters can be broken out of by malicious text, and prompt instructions alone do not prevent hallucinated `matched_skills` or score-vs-skill contradictions.
* **Pattern & Resolution:** Run Layer 1 (`UNIQUE(source, platform_job_id)` / canonical URL after stripping host tracking parameters) and Layer 2 (`jd_sha256` exact text match or `rapidfuzz.fuzz.token_sort_ratio >= 85` on `company` and `title` with a Seniority Guard checking non-conflicting level tokens such as `Junior`, `Mid`, `Senior`, `Lead`, `Intern`) before queueing LLM evaluation, flagging matches with `is_possible_duplicate = True` and `duplicate_of_job_id`. Wrap JD text in per-request random hex nonce tags (`<untrusted_jd_nonce_{hex}>...</untrusted_jd_nonce_{hex}>`) after stripping matching tag strings from the input. After LLM response, filter `matched_skills` against the `base_profile.yaml` allowlist and alias map; if a `Strong Match` drops to zero verified `matched_skills`, automatically downgrade it to `Stretch / Ambiguous` and attach `GROUNDING_WARNING`.

### Ideal Final Result (IFR)
A single-command `127.0.0.1` Docker Compose service where captured JDs are extracted cleanly from active browser tabs or CLI batches, deduplicated deterministically before token spend, recovered durably across restarts in SQLite WAL, evaluated in under 5 seconds against a strictly grounded skill profile, and permanently linked on manual application to an immutable SHA-256 CV snapshot.

## Goals vs. Non-Goals

* **In-Scope Goals:**
  * Single-user local Docker Compose stack (`FastAPI` + `asyncio.Queue` + `SQLite` WAL on named volume + `HTMX` UI + `httpx` Batch CLI Importer).
  * Chrome Extension (Manifest V3) DOM Extractor (`ld+json` `JobPosting` -> domain selectors for LinkedIn/JobsDB/Indeed -> `window.getSelection()`) with fixture unit tests and Background Service Worker `X-API-Key` auth.
  * Pre-LLM deterministic deduplication (`(source, platform_job_id)` / canonical URL unique constraint + full-text `jd_sha256` and `rapidfuzz.fuzz.token_sort_ratio >= 85` with Seniority Guard soft warnings).
  * Asynchronous Cloud Flash evaluation via `instructor` + `google-genai` (Gemini 2.5 Flash) with dynamic nonce XML fencing, `base_profile.yaml` startup validation, allowlist filtering, and `Strong Match -> Stretch / Ambiguous` downgrade on empty verified skills.
  * Orthogonal `eval_status` and `triage_status` state management with `lifespan` crash recovery and `POST /api/jobs/{id}/retry`.
  * Local CV PDF upload (`POST /api/cv/upload`, `<= 5 MB`, `%PDF-` verified) stored as SHA-256 blobs in the volume and linked on manual `APPLIED` transitions.
  * Automated `pytest` verification covering 100 real/fixture JDs with zero unhandled exceptions and `< 5s` p95 Flash evaluation latency.
* **Out-of-Scope Non-Goals:**
  * Multi-tenant accounts, login systems, Cloud VM hosting, or Raspberry Pi deployment.
  * Hacker News "Who is Hiring?", global RSS polling, and Greenhouse/Lever scheduled polling (deferred past v1).
  * Local Ollama model inference (deferred to post-v1 Future Work).
  * Auto-apply, automated form filling, automated CV rewriting, or parsing uploaded CV PDFs for LLM prompts.
  * Automated scraping behind Cloudflare, CAPTCHAs, or login walls.

## Alternatives Weighed

* **Multi-Tenant Architecture:** Rejected by author. High authentication and data-isolation complexity is unwarranted for a single-user local workflow.
* **Gmail / IMAP Job Alert Email Parser:** Rejected by author. Job alert emails from LinkedIn and JobsDB contain only titles, company names, and tracking redirect URLs without full job descriptions, forcing manual tab opening anyway.
* **JavaScript Bookmarklet Capture:** Rejected by author. Injecting fetch calls toward `http://127.0.0.1` from HTTPS job portals is blocked by browser Mixed Content and Private Network Access (PNA) security policies; replaced by a Manifest V3 Chrome Extension routing requests through its Background Service Worker.
* **Hacker News "Who is Hiring?" & Global RSS Polling:** Rejected during Round 1 audit. Feeds are heavily skewed toward US/EU senior remote roles, causing LLM rate-limit bursts and flooding the Hong Kong Junior-to-Mid triage queue.
* **Greenhouse / Lever Scheduled Polling & Local Ollama Inference (v1):** Deferred to post-v1 Future Work. Keeping v1 strictly scoped to Chrome Extension + Batch CLI ingestion and Cloud Flash inference (`instructor` + `google-genai`) keeps the `< 5s` p95 evaluation latency target achievable and avoids scope creep.
* **Automated CV Rewriting & PDF Parsing for LLM Prompts:** Rejected. Parsing uploaded CV PDFs risks leaking personal contact PII to third-party APIs, and letting an LLM rewrite CVs directly introduces hallucination risks during real job applications.
* **Host `CV_*.pdf` Folder Globbing (`mtime`) & Custom `pii_scrubber.py`:** Rejected after Goldfish review. Host globbing fails across Docker boundaries and role-specific CVs; startup Pydantic validation on `base_profile.yaml` replaces regex scrubbing.

## Key Decisions & Staging for Next Steps

All ideation blockers are resolved and ready to carry into `/egm-draft`:
1. **Runtime & State:** Single Python process (`0.0.0.0:8000` mapped to `127.0.0.1:8000`), SQLite WAL on named Docker volume, `lifespan` boot recovery (`EVALUATING -> PENDING_RETRY`, re-enqueue `CAPTURED` and due `PENDING_RETRY`), and orthogonal `eval_status` + `triage_status` columns.
2. **Ingestion & Auth:** MV3 Extension Service Worker (`X-API-Key` + strict `CORSMiddleware`) + `httpx` Batch CLI Importer hitting `POST /api/jobs/capture`; full-text `jd_sha256` pre-truncation and Head 7,000 + Tail 7,000 truncation over 14,000 chars.
3. **LLM & Grounding:** `instructor` + `google-genai` (Gemini 2.5 Flash), dynamic hex nonce XML tags, `base_profile.yaml` allowlist filtering, and `Strong Match -> Stretch / Ambiguous` downgrade with `GROUNDING_WARNING` when zero verified skills remain.
4. **CV Snapshot Isolation:** Web UI PDF upload (`POST /api/cv/upload`, `<= 5 MB`, `%PDF-`) stored strictly as local SHA-256 audit blobs, never parsed or sent to the LLM.
