"""Application outcome stages and funnel statistics (pure functions, no I/O)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

OUTCOME_STAGES: tuple[str, ...] = (
    "SCREEN",
    "INTERVIEW",
    "OFFER",
    "ACCEPTED",
    "REJECTED",
    "WITHDRAWN",
    "NO_RESPONSE",
)
STAGE_LABELS: dict[str, str] = {
    "APPLIED": "Applied, awaiting reply",
    "SCREEN": "Recruiter / HR screen",
    "INTERVIEW": "Interview",
    "OFFER": "Offer",
    "ACCEPTED": "Accepted",
    "REJECTED": "Rejected",
    "WITHDRAWN": "Withdrawn",
    "NO_RESPONSE": "No response",
}
# How far an application progressed; REJECTED/WITHDRAWN/NO_RESPONSE end it without progress.
PROGRESS_RANK: dict[str, int] = {"SCREEN": 1, "INTERVIEW": 2, "OFFER": 3, "ACCEPTED": 4}
# Any of these means the employer replied (a rejection is still a reply).
RESPONSE_STAGES = frozenset({"SCREEN", "INTERVIEW", "OFFER", "ACCEPTED", "REJECTED"})
MIN_GROUP_SIZE = 10
STALE_AFTER_DAYS = 21
UNEVALUATED_LABEL = "Not evaluated"


class InvalidEventDateError(ValueError):
    """Raised when an outcome event date is in the future."""


def resolve_event_date(value: date | str | None, today: date | None = None) -> str:
    """Default to today; reject dates more than one day ahead (allows timezone slack)."""
    current = today or date.today()
    if value in (None, ""):
        return current.isoformat()
    parsed = as_date(value) if isinstance(value, str) else value
    if parsed > current + timedelta(days=1):
        raise InvalidEventDateError(f"Event date {parsed.isoformat()} is in the future")
    return parsed.isoformat()


def as_date(value: str | date) -> date:
    """Parse an ISO date or datetime string (or pass a date through)."""
    if isinstance(value, date):
        return value
    if len(value) == 10:
        return date.fromisoformat(value)
    return datetime.fromisoformat(value).date()


@dataclass(slots=True)
class ApplicationSummary:
    """One submitted application with its outcome history condensed."""

    job_id: int
    title: str | None
    company: str | None
    source: str
    tier: str
    cv_label: str
    applied_on: date
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def current_stage(self) -> str:
        return self.events[-1]["stage"] if self.events else "APPLIED"

    @property
    def furthest_rank(self) -> int:
        return max((PROGRESS_RANK.get(e["stage"], 0) for e in self.events), default=0)

    @property
    def responded(self) -> bool:
        return any(e["stage"] in RESPONSE_STAGES for e in self.events)

    @property
    def days_to_first_response(self) -> int | None:
        for event in self.events:
            if event["stage"] in RESPONSE_STAGES:
                return max(0, (as_date(event["occurred_on"]) - self.applied_on).days)
        return None

    @property
    def last_activity_on(self) -> date:
        return as_date(self.events[-1]["occurred_on"]) if self.events else self.applied_on


@dataclass(frozen=True, slots=True)
class FunnelRow:
    """Counts and rates for one group of applications."""

    label: str
    applied: int
    responded: int
    interviews: int
    offers: int

    @property
    def enough_data(self) -> bool:
        return self.applied >= MIN_GROUP_SIZE

    def rate(self, count: int) -> float | None:
        return count / self.applied if self.applied else None

    @property
    def response_rate(self) -> float | None:
        return self.rate(self.responded)

    @property
    def interview_rate(self) -> float | None:
        return self.rate(self.interviews)

    @property
    def offer_rate(self) -> float | None:
        return self.rate(self.offers)


def build_summaries(rows: Iterable[dict[str, Any]]) -> list[ApplicationSummary]:
    """Turn repository rows (one per application, events sorted oldest first) into summaries."""
    summaries = []
    for row in rows:
        cv_label = row.get("cv_filename") or "Unknown CV"
        if row.get("cv_sha256"):
            cv_label = f"{cv_label} ({row['cv_sha256'][:8]})"
        summaries.append(
            ApplicationSummary(
                job_id=int(row["job_id"]),
                title=row.get("title"),
                company=row.get("company"),
                source=row.get("source") or "other",
                tier=row.get("tier") or UNEVALUATED_LABEL,
                cv_label=cv_label,
                applied_on=as_date(row["applied_at"]),
                events=list(row.get("events") or []),
            )
        )
    return summaries


def funnel(label: str, apps: list[ApplicationSummary]) -> FunnelRow:
    """Aggregate one group into applied / responded / interview / offer counts."""
    return FunnelRow(
        label=label,
        applied=len(apps),
        responded=sum(1 for a in apps if a.responded),
        interviews=sum(1 for a in apps if a.furthest_rank >= PROGRESS_RANK["INTERVIEW"]),
        offers=sum(1 for a in apps if a.furthest_rank >= PROGRESS_RANK["OFFER"]),
    )


def funnel_by(
    apps: list[ApplicationSummary], key: Callable[[ApplicationSummary], str]
) -> list[FunnelRow]:
    """Group applications by key and return funnels, largest groups first."""
    groups: dict[str, list[ApplicationSummary]] = {}
    for app in apps:
        groups.setdefault(key(app), []).append(app)
    rows = [funnel(label, members) for label, members in groups.items()]
    return sorted(rows, key=lambda r: (-r.applied, r.label))


def awaiting_reply(apps: list[ApplicationSummary], today: date) -> list[ApplicationSummary]:
    """Applications with no recorded outcome after STALE_AFTER_DAYS, oldest first."""
    cutoff = today - timedelta(days=STALE_AFTER_DAYS)
    stale = [a for a in apps if not a.events and a.applied_on <= cutoff]
    return sorted(stale, key=lambda a: a.applied_on)


def compute_outcome_report(rows: Iterable[dict[str, Any]], today: date) -> dict[str, Any]:
    """Build the full outcome report used by the UI and the JSON API."""
    apps = build_summaries(rows)
    response_days = [d for a in apps if (d := a.days_to_first_response) is not None]
    stage_counts = {stage: 0 for stage in STAGE_LABELS}
    for app in apps:
        stage_counts[app.current_stage] += 1
    return {
        "overall": funnel("All applications", apps),
        "by_tier": funnel_by(apps, lambda a: a.tier),
        "by_source": funnel_by(apps, lambda a: a.source),
        "by_cv": funnel_by(apps, lambda a: a.cv_label),
        "median_days_to_first_response": median(response_days) if response_days else None,
        "responses_with_dates": len(response_days),
        "current_stage_counts": stage_counts,
        "awaiting_reply": awaiting_reply(apps, today),
        "min_group_size": MIN_GROUP_SIZE,
        "stale_after_days": STALE_AFTER_DAYS,
    }


def funnel_to_dict(row: FunnelRow) -> dict[str, Any]:
    """JSON-friendly funnel row."""
    return {
        "label": row.label,
        "applied": row.applied,
        "responded": row.responded,
        "interviews": row.interviews,
        "offers": row.offers,
        "response_rate": row.response_rate,
        "interview_rate": row.interview_rate,
        "offer_rate": row.offer_rate,
        "enough_data": row.enough_data,
    }
