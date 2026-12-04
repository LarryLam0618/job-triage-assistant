"""FastAPI REST endpoints under /api/* and /health."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated

import aiosqlite
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi import status as http_status
from fastapi.responses import FileResponse

from app.api.auth import require_api_key
from app.api.schemas import (
    ApplicationEventRequest,
    CVUploadResponse,
    HealthResponse,
    HumanLabelRequest,
    JobCaptureRequest,
    JobCaptureResponse,
    JobListResponse,
    JobRetryResponse,
    JobTriageRequest,
)
from app.db.repositories import JobConflictError, JobRepository, ResourceNotFoundError
from app.services.accuracy import compute_accuracy_report, report_to_json
from app.services.cv_store import CVTooLargeError, InvalidCVError, store_cv_pdf
from app.services.dedup import canonicalize_url, clean_and_hash_jd, detect_fuzzy_duplicate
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
    """Canonicalize, deduplicate pre-LLM, persist, and enqueue a captured job."""
    cleaned_text, jd_sha256 = clean_and_hash_jd(payload.cleaned_text)
    if len(cleaned_text) < 20:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="cleaned_text must contain at least 20 non-whitespace characters",
        )

    canonical = canonicalize_url(payload.raw_url, source_hint=payload.source)
    platform_job_id = canonical.platform_job_id
    if platform_job_id is None and payload.platform_job_id:
        platform_job_id = payload.platform_job_id.strip() or None

    existing = await repo.find_layer1_duplicate(
        canonical.source, platform_job_id, canonical.canonical_url
    )
    if existing is not None:
        response.status_code = http_status.HTTP_200_OK
        return JobCaptureResponse(
            job_id=int(existing["id"]),
            eval_status=existing["eval_status"],
            duplicate_status="exact_duplicate",
            is_possible_duplicate=False,
            duplicate_of_job_id=int(existing["id"]),
        )

    dup_of_id = await repo.find_exact_jd_hash_match(jd_sha256)
    if dup_of_id is None:
        candidates = await repo.find_recent_fuzzy_candidates()
        dup_of_id = detect_fuzzy_duplicate(payload.company, payload.title, candidates)
    is_possible_dup = dup_of_id is not None

    try:
        job_id = await repo.insert_captured_job(
            source=canonical.source,
            platform_job_id=platform_job_id,
            canonical_url=canonical.canonical_url,
            raw_url=payload.raw_url,
            company=payload.company.strip() if payload.company else None,
            title=payload.title.strip() if payload.title else None,
            cleaned_jd_text=cleaned_text,
            jd_sha256=jd_sha256,
            extraction_method=payload.extraction_method,
            is_possible_duplicate=is_possible_dup,
            duplicate_of_job_id=dup_of_id,
        )
    except aiosqlite.IntegrityError:
        existing_race = await repo.find_layer1_duplicate(
            canonical.source, platform_job_id, canonical.canonical_url
        )
        if existing_race is not None:
            response.status_code = http_status.HTTP_200_OK
            return JobCaptureResponse(
                job_id=int(existing_race["id"]),
                eval_status=existing_race["eval_status"],
                duplicate_status="exact_duplicate",
                is_possible_duplicate=False,
                duplicate_of_job_id=int(existing_race["id"]),
            )
        raise

    request.app.state.worker.enqueue(job_id)
    response.status_code = http_status.HTTP_202_ACCEPTED
    return JobCaptureResponse(
        job_id=job_id,
        eval_status="CAPTURED",
        duplicate_status="possible_duplicate" if is_possible_dup else "new",
        is_possible_duplicate=is_possible_dup,
        duplicate_of_job_id=dup_of_id,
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
