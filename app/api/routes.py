"""FastAPI REST endpoints under /api/* and /health."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi import status as http_status
from fastapi.responses import FileResponse

from app.api.auth import require_api_key
from app.api.schemas import (
    AnswerRequest,
    ApplicationEventRequest,
    CoverLetterRequest,
    CVUploadResponse,
    HealthResponse,
    HumanLabelRequest,
    JobCaptureRequest,
    JobCaptureResponse,
    JobListResponse,
    JobRetryResponse,
    JobTriageRequest,
    MarkAppliedRequest,
)
from app.db.repositories import JobConflictError, JobRepository, ResourceNotFoundError
from app.services import application_pack as pack_service
from app.services import capture as capture_service
from app.services.accuracy import compute_accuracy_report, report_to_json
from app.services.alert_ingest import UploadRejectedError, ingest_raw_emails, read_eml_uploads
from app.services.cv_store import CVTooLargeError, InvalidCVError, store_cv_pdf
from app.services.dedup import canonicalize_url
from app.services.outcomes import (
    InvalidEventDateError,
    compute_outcome_report,
    funnel_to_dict,
    resolve_event_date,
)
from app.services.skill_gaps import captured_since_for, compute_skill_gaps

router = APIRouter()


def _get_repo(request: Request) -> JobRepository:
    return request.app.state.repo


RepoDep = Annotated[JobRepository, Depends(_get_repo)]
UploadPdfDep = Annotated[UploadFile, File(...)]


@router.post(
    "/api/jobs/capture",
    response_model=JobCaptureResponse,
    dependencies=[Depends(require_api_key)],
)
async def capture_job(
    payload: JobCaptureRequest,
    request: Request,
    response: Response,
    repo: RepoDep,
) -> JobCaptureResponse:
    """Canonicalize, deduplicate pre-LLM, persist, and enqueue a captured job.

    Capturing a job that so far only exists as an email-alert snippet replaces the
    snippet with the full posting and re-evaluates it.
    """
    try:
        outcome = await capture_service.capture_job(
            repo,
            request.app.state.worker,
            raw_url=payload.raw_url,
            text=payload.cleaned_text,
            extraction_method=payload.extraction_method,
            source_hint=payload.source,
            platform_job_id=payload.platform_job_id,
            company=payload.company,
            title=payload.title,
        )
    except capture_service.CaptureTextTooShortError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    response.status_code = (
        http_status.HTTP_202_ACCEPTED if outcome.queued else http_status.HTTP_200_OK
    )
    return JobCaptureResponse(
        job_id=outcome.job_id,
        eval_status=outcome.eval_status,
        duplicate_status=outcome.duplicate_status,
        is_possible_duplicate=outcome.is_possible_duplicate,
        duplicate_of_job_id=outcome.duplicate_of_job_id,
    )


@router.get("/api/jobs", response_model=JobListResponse)
async def list_jobs(
    repo: RepoDep,
    triage_status: str | None = Query(default=None),
    eval_status: str | None = Query(default=None),
    tier: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> JobListResponse:
    """List captured jobs with optional status, tier, and text filters."""
    items, total = await repo.list_jobs(
        triage_status=triage_status,
        eval_status=eval_status,
        tier=tier,
        q=q,
        limit=limit,
        offset=offset,
    )
    return JobListResponse(items=items, total=total)


@router.get("/api/jobs/{job_id}")
async def get_job(
    job_id: int,
    request: Request,
    repo: RepoDep,
) -> dict:
    """Fetch full job details, latest evaluation, and application record."""
    profile_sha = request.app.state.loaded_profile.sha256
    detail = await repo.get_job_detail(job_id, current_profile_sha256=profile_sha)
    if detail is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")
    return detail


@router.post(
    "/api/jobs/{job_id}/events",
    status_code=http_status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
)
async def add_application_event(
    job_id: int,
    payload: ApplicationEventRequest,
    repo: RepoDep,
) -> dict:
    """Record an outcome (screen, interview, offer, rejection, ...) for an applied job."""
    try:
        occurred_on = resolve_event_date(payload.occurred_on)
        return await repo.add_application_event(
            job_id, stage=payload.stage, occurred_on=occurred_on, notes=payload.notes
        )
    except InvalidEventDateError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete(
    "/api/jobs/{job_id}/events/{event_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_application_event(job_id: int, event_id: int, repo: RepoDep) -> Response:
    """Remove a mistaken outcome event."""
    try:
        await repo.delete_application_event(job_id, event_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.get("/api/outcomes")
async def get_outcomes(repo: RepoDep) -> dict:
    """Application funnel overall and by tier, source and CV, plus stale applications."""
    report = compute_outcome_report(await repo.list_application_outcome_rows(), date.today())
    return {
        **report,
        "overall": funnel_to_dict(report["overall"]),
        "by_tier": [funnel_to_dict(r) for r in report["by_tier"]],
        "by_source": [funnel_to_dict(r) for r in report["by_source"]],
        "by_cv": [funnel_to_dict(r) for r in report["by_cv"]],
        "awaiting_reply": [
            {
                "job_id": a.job_id,
                "title": a.title,
                "company": a.company,
                "applied_on": a.applied_on.isoformat(),
            }
            for a in report["awaiting_reply"]
        ],
    }


@router.get("/api/alerts", dependencies=[Depends(require_api_key)])
async def get_alert_status(request: Request, repo: RepoDep) -> dict:
    """Email-alert configuration, last run and recently ingested emails."""
    poller = request.app.state.alert_poller
    return {
        "configured": poller.configured,
        "last_run_at": poller.last_run_at,
        "last_error": poller.last_error,
        "last_summary": poller.last_summary.as_dict() if poller.last_summary else None,
        "recent_emails": await repo.list_alert_messages(),
    }


@router.post("/api/alerts/check", dependencies=[Depends(require_api_key)])
async def check_alert_emails(request: Request) -> dict:
    """Read the mailbox now and capture jobs from new alert emails."""
    poller = request.app.state.alert_poller
    if not poller.configured:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Email alerts are not configured (set IMAP_USER and IMAP_PASSWORD)",
        )
    try:
        summary = await poller.run_once()
    except Exception as exc:  # noqa: BLE001 - report mailbox errors to the caller
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY, detail=poller.last_error or str(exc)
        ) from exc
    return summary.as_dict()


@router.post("/api/alerts/import", dependencies=[Depends(require_api_key)])
async def import_alert_emails(
    request: Request,
    repo: RepoDep,
    files: Annotated[list[UploadFile], File(...)],
) -> dict:
    """Import saved .eml alert emails (any sender; links still limited to job portals)."""
    try:
        raws = await read_eml_uploads(files)
    except UploadRejectedError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    summary = await ingest_raw_emails(
        repo, request.app.state.worker, raws, via="upload", allowed_domains=None
    )
    return summary.as_dict()


@router.put("/api/jobs/{job_id}/label", dependencies=[Depends(require_api_key)])
async def put_human_label(job_id: int, payload: HumanLabelRequest, repo: RepoDep) -> dict:
    """Save your own tier judgment for an evaluated job."""
    try:
        return await repo.upsert_human_label(
            job_id, tier=payload.tier, blind=payload.blind, notes=payload.notes
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete(
    "/api/jobs/{job_id}/label",
    status_code=http_status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_human_label(job_id: int, repo: RepoDep) -> Response:
    """Remove your label for a job."""
    try:
        await repo.delete_human_label(job_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.get("/api/accuracy")
async def get_accuracy(repo: RepoDep, blind_only: bool = Query(default=True)) -> dict:
    """How often the evaluator's tier matches your own labels."""
    report = compute_accuracy_report(await repo.list_label_comparison_rows(), blind_only=blind_only)
    return report_to_json(report)


@router.get("/api/skills/gaps")
async def get_skill_gaps(
    request: Request,
    repo: RepoDep,
    window: str = Query(default="90"),
    include_rejects: bool = Query(default=False),
) -> dict:
    """Most frequently missing skills across evaluated jobs in the window."""
    window, since = captured_since_for(window)
    report = compute_skill_gaps(
        await repo.list_latest_evaluations_for_gaps(since),
        request.app.state.loaded_profile,
        include_rejects=include_rejects,
    )
    return {**report, "window": window, "gaps": [g.as_dict() for g in report["gaps"]]}


@router.post(
    "/api/jobs/{job_id}/retry",
    status_code=http_status.HTTP_202_ACCEPTED,
    response_model=JobRetryResponse,
    dependencies=[Depends(require_api_key)],
)
async def retry_job(
    job_id: int,
    request: Request,
    repo: RepoDep,
) -> JobRetryResponse:
    """Reset a FAILED_PERMANENT or PENDING_RETRY job to CAPTURED and re-enqueue."""
    try:
        await repo.reset_job_for_retry(job_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    request.app.state.worker.enqueue(job_id)
    return JobRetryResponse(job_id=job_id, eval_status="CAPTURED")


@router.patch(
    "/api/jobs/{job_id}/triage",
    dependencies=[Depends(require_api_key)],
)
async def triage_job(
    job_id: int,
    payload: JobTriageRequest,
    repo: RepoDep,
) -> dict:
    """Update orthogonal human triage status and link CV snapshot on APPLIED."""
    try:
        return await repo.update_triage_status(
            job_id=job_id,
            triage_status=payload.triage_status,
            cv_sha256=payload.cv_sha256,
            notes=payload.notes,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc


_ANSWER_KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")


@router.get("/api/answers", dependencies=[Depends(require_api_key)])
async def list_answers(repo: RepoDep) -> dict:
    """Return the local answer bank (never sent to the LLM)."""
    return {"answers": await repo.list_answers()}


@router.put("/api/answers/{key}", dependencies=[Depends(require_api_key)])
async def put_answer(key: str, payload: AnswerRequest, repo: RepoDep) -> dict:
    """Create or update one answer bank entry."""
    if not _ANSWER_KEY_RE.match(key):
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Answer key must be 1-64 lowercase letters, digits or underscores",
        )
    await repo.upsert_answer(key, payload.label.strip(), payload.answer, payload.sort_order)
    return {"answers": await repo.list_answers()}


@router.delete(
    "/api/answers/{key}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
)
async def delete_answer(key: str, repo: RepoDep) -> Response:
    """Delete one answer bank entry."""
    await repo.delete_answer(key)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


async def generate_pack_or_http_error(request: Request, job_id: int) -> dict:
    """Shared by the API and UI: generate a pack and map failures to HTTP errors."""
    try:
        return await pack_service.create_pack(
            request.app.state.repo,
            request.app.state.pack_handler,
            job_id,
            max_daily_packs=request.app.state.settings.max_daily_packs,
            current_profile_sha256=request.app.state.loaded_profile.sha256,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except pack_service.PackUnavailableError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except pack_service.PackQuotaExceededError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
        ) from exc
    except Exception as exc:  # LLM / network failure: report, never crash the server
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not generate the pack: {type(exc).__name__}",
        ) from exc


@router.post("/api/jobs/{job_id}/pack", dependencies=[Depends(require_api_key)])
async def create_pack(job_id: int, request: Request) -> dict:
    """Generate a new application pack (CV suggestions + cover letter draft)."""
    return await generate_pack_or_http_error(request, job_id)


@router.get("/api/jobs/{job_id}/pack", dependencies=[Depends(require_api_key)])
async def get_pack(job_id: int, repo: RepoDep) -> dict:
    """Return the latest application pack for a job."""
    pack = await repo.get_latest_pack(job_id)
    if pack is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="No pack yet")
    return pack


@router.put("/api/jobs/{job_id}/pack/cover-letter", dependencies=[Depends(require_api_key)])
async def put_cover_letter(job_id: int, payload: CoverLetterRequest, repo: RepoDep) -> dict:
    """Save the user's edited cover letter."""
    try:
        await repo.update_pack_cover_letter(job_id, payload.text)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    pack = await repo.get_latest_pack(job_id)
    assert pack is not None
    return pack


async def mark_applied(
    repo: JobRepository, job_id: int, cv_sha256: str | None, notes: str | None
) -> dict:
    """Mark a job APPLIED with the given CV, or the newest uploaded CV when none is given."""
    if cv_sha256 is None:
        blobs = await repo.list_cv_blobs()
        if not blobs:
            raise JobConflictError(
                "Upload the CV you sent (CV Snapshots page) before marking the job as applied."
            )
        cv_sha256 = blobs[0]["sha256"]
    return await repo.update_triage_status(job_id, "APPLIED", cv_sha256=cv_sha256, notes=notes)


@router.post("/api/jobs/{job_id}/applied", dependencies=[Depends(require_api_key)])
async def post_applied(job_id: int, payload: MarkAppliedRequest, repo: RepoDep) -> dict:
    """Record that the user submitted the application themselves."""
    try:
        detail = await mark_applied(repo, job_id, payload.cv_sha256, payload.notes)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return {"job_id": job_id, "triage_status": detail["triage_status"]}


async def _panel_job(repo: JobRepository, job_id: int) -> dict:
    detail = await repo.get_job_detail(job_id)
    assert detail is not None
    evaluation = detail.get("evaluation") or {}
    return {
        "job_id": job_id,
        "title": detail.get("title"),
        "company": detail.get("company"),
        "url": detail.get("raw_url") or detail.get("canonical_url"),
        "tier": evaluation.get("tier"),
        "triage_status": detail.get("triage_status"),
        "pack": await repo.get_latest_pack(job_id),
    }


@router.get("/api/panel", dependencies=[Depends(require_api_key)])
async def get_panel(
    repo: RepoDep,
    url: str | None = Query(default=None, max_length=4000),
    job_id: int | None = Query(default=None),
) -> dict:
    """Everything the extension side panel shows: matched job, its pack, answers, recent packs."""
    matched: dict | None = None
    if job_id is not None:
        if await repo.get_job_detail(job_id) is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")
        matched = await _panel_job(repo, job_id)
    elif url and url.startswith(("http://", "https://")):
        canonical = canonicalize_url(url)
        row = await repo.find_layer1_duplicate(
            canonical.source, canonical.platform_job_id, canonical.canonical_url
        )
        if row is not None:
            matched = await _panel_job(repo, int(row["id"]))
    return {
        "job": matched,
        "answers": await repo.list_answers(),
        "recent": await repo.list_recent_packs(),
    }


@router.post(
    "/api/cv/upload",
    response_model=CVUploadResponse,
    dependencies=[Depends(require_api_key)],
)
async def upload_cv(
    request: Request,
    response: Response,
    file: UploadPdfDep,
    repo: RepoDep,
) -> CVUploadResponse:
    """Store an immutable SHA-256 CV PDF audit snapshot without parsing text."""
    blob_dir: Path = request.app.state.settings.cv_blob_dir
    try:
        stored = await store_cv_pdf(file, blob_dir)
    except InvalidCVError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except CVTooLargeError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc

    row, created = await repo.upsert_cv_blob(
        sha256=stored.sha256,
        original_filename=stored.original_filename,
        size_bytes=stored.size_bytes,
        storage_path=stored.storage_path,
    )
    response.status_code = http_status.HTTP_201_CREATED if created else http_status.HTTP_200_OK
    return CVUploadResponse(
        sha256=row["sha256"],
        original_filename=row["original_filename"],
        size_bytes=int(row["size_bytes"]),
        duplicate=not created,
    )


@router.get("/api/cv/{sha256}/download")
async def download_cv(
    sha256: str,
    repo: RepoDep,
) -> FileResponse:
    """Stream an archived CV PDF snapshot by SHA-256."""
    blob = await repo.get_cv_blob(sha256)
    if blob is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="CV blob not found")
    storage_path = Path(blob["storage_path"])
    if not storage_path.is_file():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="CV blob missing on disk"
        )
    return FileResponse(
        path=storage_path,
        media_type="application/pdf",
        filename=blob["original_filename"],
    )


@router.get("/health", response_model=HealthResponse)
async def health(
    request: Request,
    repo: RepoDep,
) -> HealthResponse:
    """Verify SQLite WAL readiness, loaded profile, and queue depth."""
    try:
        total_jobs = await repo.health_check()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc}",
        ) from exc

    return HealthResponse(
        status="ok",
        total_jobs=total_jobs,
        queue_depth=request.app.state.worker.queue.qsize(),
        profile_sha256=request.app.state.loaded_profile.sha256,
    )
