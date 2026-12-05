"""Pydantic request and response schemas for REST API endpoints."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field


class JobCaptureRequest(BaseModel):
    """Payload submitted by Chrome MV3 Extension or Batch CLI Importer."""

    source: Literal["linkedin", "jobsdb", "indeed", "cli", "other"] = "other"
    raw_url: str = Field(min_length=1, max_length=2048)
    platform_job_id: str | None = Field(default=None, max_length=128)
    company: str | None = Field(default=None, max_length=256)
    title: str | None = Field(default=None, max_length=256)
    cleaned_text: str = Field(min_length=20)
    extraction_method: Literal["json_ld", "selector", "selection", "cli_batch"] = "selector"


class JobCaptureResponse(BaseModel):
    """Capture response indicating async queue acceptance or exact deduplication."""

    job_id: int
    eval_status: str
    duplicate_status: Literal["new", "exact_duplicate", "possible_duplicate", "upgraded_from_alert"]
    is_possible_duplicate: bool = False
    duplicate_of_job_id: int | None = None


class JobTriageRequest(BaseModel):
    """Orthogonal human triage update payload."""

    triage_status: Literal["NEW", "SHORTLISTED", "DISMISSED", "APPLIED"]
    cv_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    notes: str | None = Field(default=None, max_length=2000)


class JobRetryResponse(BaseModel):
    """Response for manual job re-evaluation trigger."""

    job_id: int
    eval_status: str


class CVUploadResponse(BaseModel):
    """Metadata returned after storing an immutable CV PDF blob."""

    sha256: str
    original_filename: str
    size_bytes: int
    duplicate: bool = False


class JobListResponse(BaseModel):
    """Paginated job listing response."""

    items: list[dict[str, Any]]
    total: int


class HealthResponse(BaseModel):
    """Service readiness payload."""

    status: str
    total_jobs: int
    queue_depth: int
    profile_sha256: str


class ApplicationEventRequest(BaseModel):
    """Outcome event appended to a submitted application."""

    stage: Literal[
        "SCREEN", "INTERVIEW", "OFFER", "ACCEPTED", "REJECTED", "WITHDRAWN", "NO_RESPONSE"
    ]
    occurred_on: date | None = None
    notes: str | None = Field(default=None, max_length=1000)


class HumanLabelRequest(BaseModel):
    """Your own tier judgment for an evaluated job."""

    tier: Literal["Strong Match", "Stretch / Ambiguous", "Hard Reject"]
    blind: bool = False
    notes: str | None = Field(default=None, max_length=1000)


class AnswerRequest(BaseModel):
    """One reusable answer for application-form screening questions."""

    label: str = Field(min_length=1, max_length=200)
    answer: str = Field(max_length=4000)
    sort_order: int = Field(default=100, ge=0, le=10000)


class CoverLetterRequest(BaseModel):
    """User-edited cover letter; null restores the generated draft."""

    text: str | None = Field(default=None, max_length=8000)


class MarkAppliedRequest(BaseModel):
    """Record that the user submitted the application themselves."""

    cv_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    notes: str | None = Field(default=None, max_length=2000)
