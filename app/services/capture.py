"""Shared capture path: canonicalize, deduplicate before the LLM, persist, enqueue."""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from app.db.repositories import JobRepository
from app.services.dedup import canonicalize_url, clean_and_hash_jd, detect_fuzzy_duplicate
from app.services.worker import EvalWorker

EMAIL_ALERT_METHOD = "email_alert"
MIN_TEXT_CHARS = 20


class CaptureTextTooShortError(ValueError):
    """Raised when the cleaned text is too short to evaluate."""


@dataclass(frozen=True, slots=True)
class CaptureOutcome:
    """Result of one capture attempt."""

    job_id: int
    eval_status: str
    duplicate_status: str  # new | possible_duplicate | exact_duplicate | upgraded_from_alert
    is_possible_duplicate: bool
    duplicate_of_job_id: int | None

    @property
    def queued(self) -> bool:
        return self.duplicate_status != "exact_duplicate"


async def capture_job(
    repo: JobRepository,
    worker: EvalWorker,
    *,
    raw_url: str,
    text: str,
    extraction_method: str,
    source_hint: str | None = None,
    platform_job_id: str | None = None,
    company: str | None = None,
    title: str | None = None,
) -> CaptureOutcome:
    """Capture one job; a full capture of an email-alert snippet upgrades it in place."""
    cleaned_text, jd_sha256 = clean_and_hash_jd(text)
    if len(cleaned_text) < MIN_TEXT_CHARS:
        raise CaptureTextTooShortError(
            f"cleaned_text must contain at least {MIN_TEXT_CHARS} non-whitespace characters"
        )
    company = company.strip() if company and company.strip() else None
    title = title.strip() if title and title.strip() else None

    canonical = canonicalize_url(raw_url, source_hint=source_hint)
    job_platform_id = canonical.platform_job_id
    if job_platform_id is None and platform_job_id:
        job_platform_id = platform_job_id.strip() or None

    existing = await repo.find_layer1_duplicate(
        canonical.source, job_platform_id, canonical.canonical_url
    )
    if existing is not None:
        return await _existing_outcome(
            repo, worker, existing, cleaned_text, jd_sha256, extraction_method, company, title
        )

    dup_of_id = await repo.find_exact_jd_hash_match(jd_sha256)
    if dup_of_id is None:
        candidates = await repo.find_recent_fuzzy_candidates()
        dup_of_id = detect_fuzzy_duplicate(company, title, candidates)

    try:
        job_id = await repo.insert_captured_job(
            source=canonical.source,
            platform_job_id=job_platform_id,
            canonical_url=canonical.canonical_url,
            raw_url=raw_url,
            company=company,
            title=title,
            cleaned_jd_text=cleaned_text,
            jd_sha256=jd_sha256,
            extraction_method=extraction_method,
            is_possible_duplicate=dup_of_id is not None,
            duplicate_of_job_id=dup_of_id,
        )
    except aiosqlite.IntegrityError:
        race = await repo.find_layer1_duplicate(
            canonical.source, job_platform_id, canonical.canonical_url
        )
        if race is None:
            raise
        return await _existing_outcome(
            repo, worker, race, cleaned_text, jd_sha256, extraction_method, company, title
        )

    worker.enqueue(job_id)
    return CaptureOutcome(
        job_id=job_id,
        eval_status="CAPTURED",
        duplicate_status="possible_duplicate" if dup_of_id is not None else "new",
        is_possible_duplicate=dup_of_id is not None,
        duplicate_of_job_id=dup_of_id,
    )


async def _existing_outcome(
    repo: JobRepository,
    worker: EvalWorker,
    existing: dict,
    cleaned_text: str,
    jd_sha256: str,
    extraction_method: str,
    company: str | None,
    title: str | None,
) -> CaptureOutcome:
    job_id = int(existing["id"])
    if (
        existing.get("extraction_method") == EMAIL_ALERT_METHOD
        and extraction_method != EMAIL_ALERT_METHOD
    ):
        await repo.upgrade_alert_job_text(
            job_id,
            cleaned_jd_text=cleaned_text,
            jd_sha256=jd_sha256,
            extraction_method=extraction_method,
            company=company,
            title=title,
        )
        worker.enqueue(job_id)
        return CaptureOutcome(
            job_id=job_id,
            eval_status="CAPTURED",
            duplicate_status="upgraded_from_alert",
            is_possible_duplicate=False,
            duplicate_of_job_id=None,
        )
    return CaptureOutcome(
        job_id=job_id,
        eval_status=existing["eval_status"],
        duplicate_status="exact_duplicate",
        is_possible_duplicate=False,
        duplicate_of_job_id=job_id,
    )
