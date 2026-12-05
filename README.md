# Local-First IT Job Search Triage & CV Gap-Analysis Tool

[![ci](https://github.com/LarryLam0618/job-triage-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/LarryLam0618/job-triage-assistant/actions/workflows/ci.yml)

Single-user, local-first (`127.0.0.1`) job triage and CV gap-analysis tool built with **FastAPI**, **SQLite WAL**, **HTMX**, **Instructor + Gemini 2.5 Flash**, **Docker Compose**, and a **Chrome Manifest V3 Extension**.

## Architecture Highlights

* **Zero Anti-Scraping Fighting:** Captures already-rendered job postings from Chrome via an MV3 Background Service Worker (`ld+json` `JobPosting` -> per-domain selectors for LinkedIn, JobsDB, Indeed -> `window.getSelection()`), plus an HTTP-backed Batch CLI Importer (`typer` + `httpx`).
* **Pre-LLM Deterministic Deduplication:** Canonicalizes portal tracking URLs (`UNIQUE(source, platform_job_id)` and `UNIQUE(canonical_url)`), hashes full cleaned JD text (`jd_sha256`), and flags cross-board reposts via `rapidfuzz.fuzz.token_sort_ratio >= 85` gated by a Seniority Guard.
* **Durable Single-Process Queue & Orthogonal State:** FastAPI and `asyncio.Queue` share a single Python process with SQLite WAL (`busy_timeout=5000`) on a named Docker volume. Startup `lifespan` resets interrupted `EVALUATING` jobs to `PENDING_RETRY` and re-enqueues due jobs. Human `triage_status` (`NEW | SHORTLISTED | DISMISSED | APPLIED`) operates independently of `eval_status`.
* **PII Isolation & Grounding Guardrails:** Only `config/base_profile.yaml` (validated at startup with contact/PII keys forbidden) is sent to Gemini 2.5 Flash inside per-request hex nonce XML fences (`<untrusted_jd_nonce_{hex}>`). Uploaded CV PDFs (`<= 5 MB`, `%PDF-` verified) stay strictly inside the local volume as SHA-256 audit blobs. LLM `matched_skills` are post-filtered against `base_profile.yaml` + aliases, downgrading empty `Strong Match` verdicts to `Stretch / Ambiguous` with `GROUNDING_WARNING`. Every `Hard Reject` must quote `rejection_evidence` verbatim from the posting; if the quote is missing or not found in the JD (after case, width, quote and whitespace normalization), the job is downgraded to `Stretch / Ambiguous` and flagged `UNVERIFIED_REJECT` instead of being hidden.

* **Job-Alert Email Ingestion:** Instead of scraping job sites, the app reads the alert emails JobsDB, LinkedIn and Indeed already send for your saved searches. It connects read-only over IMAP (Gmail app password, optionally limited to one label such as `Job Alerts`), polls every `EMAIL_POLL_MINUTES`, and processes each Message-ID once; saved `.eml` files can be imported on the **Email Alerts** page (`/ui/alerts`) or via `POST /api/alerts/import`. Job links are mapped to platform job IDs (click-tracking wrappers that carry the target URL are decoded locally, nothing is fetched), deduplicated with the same pipeline as browser captures, and evaluated as **snippets** with a snippet-aware prompt (`prompt_version` `v2-snippet`). Capturing the full posting later with the extension replaces the snippet and re-evaluates the job (`duplicate_status: upgraded_from_alert`).
* **Accuracy Check Against Your Own Judgment:** The **Label** queue (`/ui/labels`) shows evaluated postings one at a time with the AI verdict hidden, so you label each as Strong / Stretch / Hard Reject without being anchored. The **Accuracy** page (`/ui/accuracy`, JSON at `GET /api/accuracy`) reports agreement, Cohen's kappa, a confusion matrix, the wrongly-hidden rate (jobs you would look at that the tool marks Hard Reject) with Wilson 95% intervals, how much the Hard Reject evidence check changes that rate, results per prompt version/model, and every disagreement. Labels can also be set with `PUT /api/jobs/{id}/label`.
* **Skill Gap Ranking:** The **Skill Gaps** page (`/ui/skills`, JSON at `GET /api/skills/gaps?window=30|90|all&include_rejects=false`) ranks the skills most often missing across evaluated jobs, counted once per job. A keyword only counts if it literally appears in the posting, aliases from `base_profile.yaml` group spellings (`k8s` and `Kubernetes`), and skills already in the profile are left out. Columns split counts by Stretch and Strong jobs and by jobs you applied to.
* **Application Packs (you still press Submit):** **Prepare application** on a job page (`/ui/jobs/{id}/pack`, or `POST /api/jobs/{id}/pack`) asks Gemini for CV bullet rewrites and a cover letter draft from the full posting and `base_profile.yaml`. Every CV suggestion must name a profile project and quote its summary or stack word for word; suggestions that fail that check, claim a skill the posting asks for but the profile lacks, or claim more years than the profile states are removed and listed with the reason. The cover letter is kept, but each unsupported skill or inflated years claim is shown as a warning. Edits to the letter are saved. **Answers** (`/ui/answers`, `GET/PUT /api/answers/{key}`) stores your reusable screening answers (salary, notice period, right to work, links) locally; they are never sent to the LLM. Packs are capped at `MAX_DAILY_PACKS` per UTC day and refused for snippet-only alert jobs. Nothing is ever submitted to an employer: after you submit, **I submitted this application** marks the job `APPLIED` with a CV snapshot so outcome tracking starts.
* **Extension Side Panel:** Press `Alt+P` on a job or application page to open the side panel. It matches the page URL to a captured job (`GET /api/panel`), or lets you pick a job with a pack, and lists the cover letter, CV bullets and saved answers with Copy buttons, plus the same **I submitted this application** button. It reads the page URL only when you press the shortcut (`activeTab`), and never reads or fills the employer's form.
* **Outcome Tracking:** After marking a job `APPLIED`, log replies on its detail page (`SCREEN`, `INTERVIEW`, `OFFER`, `ACCEPTED`, `REJECTED`, `WITHDRAWN`, `NO_RESPONSE`) as an append-only, dated history. The **Outcomes** page (`/ui/outcomes`, JSON at `GET /api/outcomes`) shows reply, interview and offer rates overall and by triage tier, CV version and source, the median days to first reply, and applications with no reply after 21 days. Groups under 10 applications are marked too few to compare. Events can also be recorded with `POST /api/jobs/{id}/events`.

## Quick Start (Docker Compose)

1. Copy configuration templates and fill in secrets:
   ```sh
   cp .env.example .env
   cp config/base_profile.example.yaml config/base_profile.yaml
   ```
   Edit `.env` (`APP_API_KEY`, `GEMINI_API_KEY`, and optionally `EXTENSION_ID`) and `config/base_profile.yaml` (skills, aliases, and projects only — never add name, email, phone, or address).
2. Build and start on `127.0.0.1:8000`:
   ```sh
   docker compose up --build -d
   curl -f http://127.0.0.1:8000/health
   ```
3. Open the HTMX dashboard at `http://127.0.0.1:8000`.

## Chrome Extension (Manifest V3) Setup

1. Open `chrome://extensions` in Chrome and enable **Developer mode**.
2. Click **Load unpacked** and select the `extension/` folder.
3. Open the extension's **Options** page, confirm `http://127.0.0.1:8000`, and paste your `APP_API_KEY` from `.env`. Press `Alt+S` (or click the extension icon) on any LinkedIn, JobsDB, or Indeed job page to capture. Press `Alt+P` to open the application side panel (Chrome 116+). If a shortcut does nothing, set it at `chrome://extensions/shortcuts`.

## Batch CLI Importer

```sh
uv run job-triage-cli ingest-batch tests/fixtures/jds_100.jsonl --api-key "<APP_API_KEY>"
```

## Verification & Tests

```sh
# Python lint, formatting, unit, crash-recovery, and 100-JD replay tests
uv run ruff check app tests
uv run ruff format --check app tests
uv run pytest -v

# Chrome Extension DOM extractor Vitest suite
cd extension && npm install && npm test
```
