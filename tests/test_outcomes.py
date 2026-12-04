"""Outcome funnel statistics and event-date validation."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services.outcomes import (
    InvalidEventDateError,
    awaiting_reply,
    build_summaries,
    compute_outcome_report,
    resolve_event_date,
)

TODAY = date(2026, 12, 5)


def _row(job_id: int, applied: str, events: list[tuple[str, str]], **extra: Any) -> dict:
    return {
        "job_id": job_id,
        "applied_at": f"{applied}T09:00:00+00:00",
        "cv_sha256": extra.get("cv_sha256", "a" * 64),
        "cv_filename": extra.get("cv_filename", "cv_v1.pdf"),
        "title": f"Role {job_id}",
        "company": "Co",
        "source": extra.get("source", "jobsdb"),
        "tier": extra.get("tier", "Strong Match"),
        "events": [{"stage": s, "occurred_on": d} for s, d in events],
    }


def test_summary_stage_progress_and_reply_timing() -> None:
    [app] = build_summaries(
        [
            _row(
                1,
                "2026-11-01",
                [("SCREEN", "2026-11-04"), ("INTERVIEW", "2026-11-10"), ("REJECTED", "2026-11-20")],
            )
        ]
    )
    assert app.current_stage == "REJECTED"
    assert app.furthest_rank == 2  # reached interview before the rejection
    assert app.responded is True
    assert app.days_to_first_response == 3


def test_rejection_counts_as_reply_but_no_response_does_not() -> None:
    rejected, ghosted, waiting = build_summaries(
        [
            _row(1, "2026-11-01", [("REJECTED", "2026-11-02")]),
            _row(2, "2026-11-01", [("NO_RESPONSE", "2026-11-30")]),
            _row(3, "2026-11-01", []),
        ]
    )
    assert rejected.responded and rejected.furthest_rank == 0
    assert not ghosted.responded and ghosted.days_to_first_response is None
    assert waiting.current_stage == "APPLIED"


def test_report_funnels_by_tier_and_small_group_flag() -> None:
    rows = [_row(i, "2026-11-01", [("INTERVIEW", "2026-11-05")]) for i in range(1, 11)]
    rows += [
        _row(11, "2026-11-01", [("REJECTED", "2026-11-03")], tier="Stretch / Ambiguous"),
        _row(12, "2026-11-01", [], tier="Stretch / Ambiguous"),
        _row(13, "2026-11-01", [("OFFER", "2026-11-09")], tier=None, source="linkedin"),
    ]
    report = compute_outcome_report(rows, TODAY)

    overall = report["overall"]
    assert (overall.applied, overall.responded, overall.interviews, overall.offers) == (
        13,
        12,
        11,
        1,
    )
    by_tier = {r.label: r for r in report["by_tier"]}
    assert by_tier["Strong Match"].interview_rate == 1.0
    assert by_tier["Strong Match"].enough_data is True
    assert by_tier["Stretch / Ambiguous"].applied == 2
    assert by_tier["Stretch / Ambiguous"].responded == 1
    assert by_tier["Stretch / Ambiguous"].enough_data is False
    assert by_tier["Not evaluated"].offers == 1
    assert report["median_days_to_first_response"] == 4
    assert report["current_stage_counts"]["APPLIED"] == 1


def test_awaiting_reply_only_lists_stale_applications_without_events() -> None:
    apps = build_summaries(
        [
            _row(1, "2026-11-01", []),  # 34 days, no events -> stale
            _row(2, "2026-11-20", []),  # 15 days -> not yet
            _row(3, "2026-10-01", [("SCREEN", "2026-10-03")]),  # has a reply
        ]
    )
    assert [a.job_id for a in awaiting_reply(apps, TODAY)] == [1]


def test_resolve_event_date() -> None:
    assert resolve_event_date(None, TODAY) == "2026-12-05"
    assert resolve_event_date("2026-11-30", TODAY) == "2026-11-30"
    assert resolve_event_date("2026-12-06", TODAY) == "2026-12-06"  # timezone slack
    with pytest.raises(InvalidEventDateError):
        resolve_event_date("2026-12-10", TODAY)
