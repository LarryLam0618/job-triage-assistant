"""HTMX UI routes protected by per-process X-CSRF-Token and loopback origin checks."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi import status as http_status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app.api.auth import verify_ui_csrf
from app.api.routes import generate_pack_or_http_error
from app.db.repositories import JobConflictError, JobRepository, ResourceNotFoundError
from app.services.accuracy import TIERS, compute_accuracy_report
from app.services.alert_ingest import (
    MAX_UPLOAD_FILES,
    UploadRejectedError,
    ingest_raw_emails,
    mask_email,
    read_eml_uploads,
)
from app.services.application_pack import DEFAULT_ANSWER_FIELDS
from app.services.cv_store import CVTooLargeError, InvalidCVError, store_cv_pdf
from app.services.evaluator import truncate_jd
from app.services.outcomes import (
    OUTCOME_STAGES,
    STAGE_LABELS,
    InvalidEventDateError,
    compute_outcome_report,
    resolve_event_date,
)
from app.services.skill_gaps import captured_since_for, compute_skill_gaps

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


def _get_repo(request: Request) -> JobRepository:
    return request.app.state.repo


RepoDep = Annotated[JobRepository, Depends(_get_repo)]
UploadPdfDep = Annotated[UploadFile, File(...)]


def _base_context(request: Request) -> dict:
    return {
        "request": request,
        "csrf_token": request.app.state.ui_csrf_token,
        "stage_labels": STAGE_LABELS,
    }


def _refresh_or_redirect(request: Request, url: str) -> Response:
    """HTMX callers reload the current page; plain form posts follow a redirect."""
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=http_status.HTTP_204_NO_CONTENT, headers={"HX-Refresh": "true"})
    return RedirectResponse(url=url, status_code=http_status.HTTP_303_SEE_OTHER)


@router.get("/", response_class=HTMLResponse)
async def inbox_page(
    request: Request,
    repo: RepoDep,
    tab: str = Query(default="all"),
    q: str = Query(default=""),
) -> HTMLResponse:
    """Render main daily triage inbox filtered by tier/status tab."""
    tier: str | None = None
    eval_status: str | None = None
    triage_status: str | None = None

    if tab == "strong":
        tier = "Strong Match"
    elif tab == "stretch":
        tier = "Stretch / Ambiguous"
    elif tab == "reject":
        tier = "Hard Reject"
    elif tab == "failed":
        eval_status = "FAILED_PERMANENT"
    elif tab == "applied":
        triage_status = "APPLIED"
    extraction_method = "email_alert" if tab == "alerts" else None

    items, total = await repo.list_jobs(
        triage_status=triage_status,
        eval_status=eval_status,
        tier=tier,
        extraction_method=extraction_method,
        q=q.strip() or None,
        limit=100,
    )
    cvs = await repo.list_cv_blobs()
    return templates.TemplateResponse(
        request,
        "inbox.html",
        {
            **_base_context(request),
            "jobs": items,
            "total": total,
            "active_tab": tab,
            "q": q,
            "cvs": cvs,
        },
    )


@router.get("/ui/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail_page(
    job_id: int,
    request: Request,
    repo: RepoDep,
) -> HTMLResponse:
    """Render full job detail, gap analysis, evaluated text drawer, and CV binding."""
    profile_sha = request.app.state.loaded_profile.sha256
    detail = await repo.get_job_detail(job_id, current_profile_sha256=profile_sha)
    if detail is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")

    evaluated_text, _ = truncate_jd(detail["cleaned_jd_text"])
    cvs = await repo.list_cv_blobs()
    return templates.TemplateResponse(
        request,
        "job_detail.html",
        {
            **_base_context(request),
            "job": detail,
            "evaluated_text": evaluated_text,
            "cvs": cvs,
            "outcome_stages": OUTCOME_STAGES,
            "tiers": TIERS,
            "today": date.today().isoformat(),
        },
    )


@router.post("/ui/jobs/{job_id}/events", dependencies=[Depends(verify_ui_csrf)])
async def ui_add_application_event(
    job_id: int,
    request: Request,
    repo: RepoDep,
    stage: Annotated[str, Form(...)],
    occurred_on: Annotated[str | None, Form()] = None,
    notes: Annotated[str | None, Form()] = None,
) -> Response:
    """Record an outcome event from the job detail or outcomes page."""
    if stage not in OUTCOME_STAGES:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown stage"
        )
    try:
        event_date = resolve_event_date(occurred_on or None)
    except (InvalidEventDateError, ValueError) as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    try:
        await repo.add_application_event(
            job_id, stage=stage, occurred_on=event_date, notes=(notes or "").strip()[:1000] or None
        )
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _refresh_or_redirect(request, f"/ui/jobs/{job_id}")


@router.post("/ui/jobs/{job_id}/events/{event_id}/delete", dependencies=[Depends(verify_ui_csrf)])
async def ui_delete_application_event(
    job_id: int, event_id: int, request: Request, repo: RepoDep
) -> Response:
    """Delete a mistaken outcome event."""
    try:
        await repo.delete_application_event(job_id, event_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _refresh_or_redirect(request, f"/ui/jobs/{job_id}")


@router.get("/ui/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request, repo: RepoDep) -> HTMLResponse:
    """Email-alert setup, status, manual check and .eml import."""
    settings = request.app.state.settings
    poller = request.app.state.alert_poller
    return templates.TemplateResponse(
        request,
        "alerts.html",
        {
            **_base_context(request),
            "poller": poller,
            "settings": settings,
            "mailbox": mask_email(settings.imap_user) if settings.imap_user else None,
            "recent": await repo.list_alert_messages(),
            "flash": request.query_params.get("result"),
            "max_files": MAX_UPLOAD_FILES,
        },
    )


def _summary_text(summary: dict) -> str:
    return (
        f"Read {summary['emails_read']} email(s): {summary['emails_new']} new, "
        f"{summary['emails_already_seen']} already imported. "
        f"Found {summary['jobs_found']} job(s): {summary['jobs_new']} added, "
        f"{summary['jobs_duplicate']} already in your inbox."
        + (
            f" {summary['unresolved_links']} link(s) could not be read."
            if summary["unresolved_links"]
            else ""
        )
    )


@router.post("/ui/alerts/check", dependencies=[Depends(verify_ui_csrf)])
async def ui_check_alerts(request: Request) -> Response:
    """Run the mailbox check now from the UI."""
    poller = request.app.state.alert_poller
    if not poller.configured:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail="Not configured")
    try:
        summary = await poller.run_once()
        message = _summary_text(summary.as_dict())
    except Exception:  # noqa: BLE001 - shown on the page via poller.last_error
        message = "Check failed; see the error below."
    return _redirect_with_message(request, message)


@router.post("/ui/alerts/import", dependencies=[Depends(verify_ui_csrf)])
async def ui_import_alerts(
    request: Request,
    repo: RepoDep,
    files: Annotated[list[UploadFile], File(...)],
) -> Response:
    """Import saved .eml files from the UI."""
    try:
        raws = await read_eml_uploads(files)
    except UploadRejectedError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    summary = await ingest_raw_emails(
        repo, request.app.state.worker, raws, via="upload", allowed_domains=None
    )
    return _redirect_with_message(request, _summary_text(summary.as_dict()))


def _redirect_with_message(request: Request, message: str) -> Response:
    url = "/ui/alerts?" + urlencode({"result": message})
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=http_status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": url})
    return RedirectResponse(url=url, status_code=http_status.HTTP_303_SEE_OTHER)


@router.get("/ui/labels", response_class=HTMLResponse)
async def label_queue_page(
    request: Request, repo: RepoDep, after: int = Query(default=0, ge=0)
) -> HTMLResponse:
    """Blind labeling: show the next unlabeled posting without the AI verdict."""
    job, remaining = await repo.next_unlabeled_job(after)
    return templates.TemplateResponse(
        request,
        "label_queue.html",
        {**_base_context(request), "job": job, "remaining": remaining, "tiers": TIERS},
    )


@router.post("/ui/jobs/{job_id}/label", dependencies=[Depends(verify_ui_csrf)])
async def ui_save_label(
    job_id: int,
    request: Request,
    repo: RepoDep,
    tier: Annotated[str, Form(...)],
    blind: Annotated[str, Form()] = "0",
    notes: Annotated[str | None, Form()] = None,
) -> Response:
    """Save your label; blind labels continue to the next job in the queue."""
    if tier not in TIERS:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown tier"
        )
    is_blind = blind == "1"
    try:
        await repo.upsert_human_label(
            job_id, tier=tier, blind=is_blind, notes=(notes or "").strip()[:1000] or None
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if is_blind:
        next_url = f"/ui/labels?after={job_id}"
        if request.headers.get("HX-Request") == "true":
            return Response(
                status_code=http_status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": next_url}
            )
        return RedirectResponse(url=next_url, status_code=http_status.HTTP_303_SEE_OTHER)
    return _refresh_or_redirect(request, f"/ui/jobs/{job_id}")


@router.post("/ui/jobs/{job_id}/label/delete", dependencies=[Depends(verify_ui_csrf)])
async def ui_delete_label(job_id: int, request: Request, repo: RepoDep) -> Response:
    """Clear your label for a job."""
    try:
        await repo.delete_human_label(job_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _refresh_or_redirect(request, f"/ui/jobs/{job_id}")


@router.get("/ui/accuracy", response_class=HTMLResponse)
async def accuracy_page(
    request: Request, repo: RepoDep, blind_only: bool = Query(default=True)
) -> HTMLResponse:
    """Render agreement between your labels and the evaluator."""
    report = compute_accuracy_report(await repo.list_label_comparison_rows(), blind_only=blind_only)
    return templates.TemplateResponse(
        request, "accuracy.html", {**_base_context(request), "report": report}
    )


@router.get("/ui/skills", response_class=HTMLResponse)
async def skill_gaps_page(
    request: Request,
    repo: RepoDep,
    window: str = Query(default="90"),
    include_rejects: bool = Query(default=False),
) -> HTMLResponse:
    """Render the ranked list of skills most often missing from evaluated jobs."""
    window, since = captured_since_for(window)
    report = compute_skill_gaps(
        await repo.list_latest_evaluations_for_gaps(since),
        request.app.state.loaded_profile,
        include_rejects=include_rejects,
    )
    return templates.TemplateResponse(
        request,
        "skill_gaps.html",
        {
            **_base_context(request),
            "report": report,
            "window": window,
            "include_rejects": include_rejects,
        },
    )


@router.get("/ui/outcomes", response_class=HTMLResponse)
async def outcomes_page(request: Request, repo: RepoDep) -> HTMLResponse:
    """Render the application funnel and stale-application list."""
    report = compute_outcome_report(await repo.list_application_outcome_rows(), date.today())
    return templates.TemplateResponse(
        request, "outcomes.html", {**_base_context(request), "report": report}
    )


@router.post("/ui/jobs/{job_id}/triage", dependencies=[Depends(verify_ui_csrf)])
async def ui_triage_job(
    job_id: int,
    request: Request,
    repo: RepoDep,
    triage_status: Annotated[str, Form(...)],
    cv_sha256: Annotated[str | None, Form()] = None,
    notes: Annotated[str | None, Form()] = None,
):
    """Update triage status from HTMX row or detail page."""
    try:
        await repo.update_triage_status(
            job_id=job_id,
            triage_status=triage_status,
            cv_sha256=cv_sha256 or None,
            notes=notes or None,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if request.headers.get("HX-Request") == "true":
        items, _ = await repo.list_jobs(limit=100)
        matched = next((item for item in items if item["id"] == job_id), None)
        if matched is not None:
            cvs = await repo.list_cv_blobs()
            return templates.TemplateResponse(
                request,
                "partials/job_row.html",
                {**_base_context(request), "job": matched, "cvs": cvs},
            )
    return RedirectResponse(url=f"/ui/jobs/{job_id}", status_code=http_status.HTTP_303_SEE_OTHER)


@router.post("/ui/jobs/{job_id}/retry", dependencies=[Depends(verify_ui_csrf)])
async def ui_retry_job(
    job_id: int,
    request: Request,
    repo: RepoDep,
):
    """Retry a FAILED_PERMANENT or PENDING_RETRY job from HTMX UI."""
    try:
        await repo.reset_job_for_retry(job_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    request.app.state.worker.enqueue(job_id)
    if request.headers.get("HX-Request") == "true":
        items, _ = await repo.list_jobs(limit=100)
        matched = next((item for item in items if item["id"] == job_id), None)
        if matched is not None:
            cvs = await repo.list_cv_blobs()
            return templates.TemplateResponse(
                request,
                "partials/job_row.html",
                {**_base_context(request), "job": matched, "cvs": cvs},
            )
    return RedirectResponse(url="/", status_code=http_status.HTTP_303_SEE_OTHER)


@router.get("/ui/cvs", response_class=HTMLResponse)
async def cv_manager_page(request: Request, repo: RepoDep) -> HTMLResponse:
    """Render uploaded SHA-256 CV snapshot manager."""
    cvs = await repo.list_cv_blobs()
    return templates.TemplateResponse(
        request,
        "cv_manager.html",
        {**_base_context(request), "cvs": cvs},
    )


@router.post("/ui/cvs/upload", dependencies=[Depends(verify_ui_csrf)])
async def ui_upload_cv(
    request: Request,
    file: UploadPdfDep,
    repo: RepoDep,
) -> RedirectResponse:
    """Upload a CV PDF snapshot via the Web UI."""
    blob_dir: Path = request.app.state.settings.cv_blob_dir
    try:
        stored = await store_cv_pdf(file, blob_dir)
    except InvalidCVError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except CVTooLargeError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc

    await repo.upsert_cv_blob(
        sha256=stored.sha256,
        original_filename=stored.original_filename,
        size_bytes=stored.size_bytes,
        storage_path=stored.storage_path,
    )
    return RedirectResponse(url="/ui/cvs", status_code=http_status.HTTP_303_SEE_OTHER)


def _hx_redirect(request: Request, url: str) -> Response:
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=http_status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": url})
    return RedirectResponse(url=url, status_code=http_status.HTTP_303_SEE_OTHER)


def _answer_rows(saved: list[dict]) -> list[dict]:
    """Suggested questions first (filled or not), then the user's own questions."""
    by_key = {row["key"]: row for row in saved}
    rows: list[dict] = []
    for order, (key, label) in enumerate(DEFAULT_ANSWER_FIELDS):
        row = by_key.pop(key, None)
        rows.append(
            {
                "key": key,
                "label": label,
                "answer": row["answer"] if row else "",
                "sort_order": order,
                "builtin": True,
            }
        )
    for row in saved:
        if row["key"] in by_key:
            rows.append({**row, "builtin": False})
    return rows


@router.get("/ui/jobs/{job_id}/pack", response_class=HTMLResponse)
async def pack_page(
    job_id: int,
    request: Request,
    repo: RepoDep,
    error: str | None = Query(default=None, max_length=500),
) -> HTMLResponse:
    """Application pack: CV suggestions, cover letter, answers, and the applied button."""
    detail = await repo.get_job_detail(
        job_id, current_profile_sha256=request.app.state.loaded_profile.sha256
    )
    if detail is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")
    pack = await repo.get_latest_pack(job_id)
    answers = [row for row in await repo.list_answers() if row["answer"].strip()]
    return templates.TemplateResponse(
        request,
        "application_pack.html",
        {
            **_base_context(request),
            "job": detail,
            "pack": pack,
            "pack_is_stale": bool(
                pack and pack["profile_sha256"] != request.app.state.loaded_profile.sha256
            ),
            "answers": answers,
            "cvs": await repo.list_cv_blobs(),
            "error": error,
            "packs_left": max(
                0,
                request.app.state.settings.max_daily_packs - await repo.count_daily_packs(),
            ),
        },
    )


@router.post("/ui/jobs/{job_id}/pack", dependencies=[Depends(verify_ui_csrf)])
async def ui_generate_pack(job_id: int, request: Request) -> Response:
    """Generate (or regenerate) the pack, then reload the pack page."""
    try:
        await generate_pack_or_http_error(request, job_id)
    except HTTPException as exc:
        if exc.status_code == http_status.HTTP_404_NOT_FOUND:
            raise
        return _hx_redirect(
            request, f"/ui/jobs/{job_id}/pack?" + urlencode({"error": str(exc.detail)})
        )
    return _hx_redirect(request, f"/ui/jobs/{job_id}/pack")


@router.post("/ui/jobs/{job_id}/pack/cover-letter", dependencies=[Depends(verify_ui_csrf)])
async def ui_save_cover_letter(
    job_id: int,
    request: Request,
    repo: RepoDep,
    text: Annotated[str, Form(max_length=8000)] = "",
    reset: Annotated[str | None, Form()] = None,
) -> Response:
    """Save the edited cover letter, or restore the generated draft."""
    try:
        await repo.update_pack_cover_letter(job_id, None if reset else text)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _hx_redirect(request, f"/ui/jobs/{job_id}/pack")


@router.get("/ui/answers", response_class=HTMLResponse)
async def answers_page(request: Request, repo: RepoDep) -> HTMLResponse:
    """Answer bank for screening questions."""
    return templates.TemplateResponse(
        request,
        "answers.html",
        {**_base_context(request), "rows": _answer_rows(await repo.list_answers())},
    )


_SLUG_RE = re.compile(r"[^a-z0-9]+")


@router.post("/ui/answers", dependencies=[Depends(verify_ui_csrf)])
async def ui_save_answer(
    request: Request,
    repo: RepoDep,
    label: Annotated[str, Form(min_length=1, max_length=200)],
    answer: Annotated[str, Form(max_length=4000)] = "",
    key: Annotated[str | None, Form(max_length=64)] = None,
    sort_order: Annotated[int, Form(ge=0, le=10000)] = 100,
) -> Response:
    """Save one answer; a new question gets a key derived from its label."""
    clean_key = (key or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{1,64}", clean_key):
        clean_key = ("q_" + _SLUG_RE.sub("_", label.lower()).strip("_"))[:64].rstrip("_")
    if not answer.strip():
        await repo.delete_answer(clean_key)
    else:
        await repo.upsert_answer(clean_key, label.strip(), answer.strip(), sort_order)
    return _hx_redirect(request, "/ui/answers")


@router.post("/ui/answers/{key}/delete", dependencies=[Depends(verify_ui_csrf)])
async def ui_delete_answer(key: str, request: Request, repo: RepoDep) -> Response:
    """Delete one answer."""
    await repo.delete_answer(key)
    return _hx_redirect(request, "/ui/answers")
