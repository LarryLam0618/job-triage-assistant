"""Accuracy metrics: agreement, kappa, wrongly-hidden rate, guard effect, intervals."""

from __future__ import annotations

import pytest

from app.services.accuracy import (
    cohens_kappa,
    compute_accuracy_report,
    report_to_json,
    wilson_interval,
)

S, T, R = "Strong Match", "Stretch / Ambiguous", "Hard Reject"


def _row(
    job_id: int,
    human: str,
    ai: str,
    *,
    blind: bool = True,
    unverified: bool = False,
    prompt: str = "v2",
) -> dict:
    return {
        "job_id": job_id,
        "human_tier": human,
        "ai_tier": ai,
        "blind": blind,
        "rejection_unverified": unverified,
        "prompt_version": prompt,
        "model": "gemini-2.5-flash",
        "title": f"Role {job_id}",
        "company": "Co",
        "notes": None,
    }


def test_wilson_interval_known_values() -> None:
    low, high = wilson_interval(0, 20)
    assert low == 0.0 and high == pytest.approx(0.1611, abs=1e-3)
    low, high = wilson_interval(5, 10)
    assert (low, high) == (pytest.approx(0.2366, abs=1e-3), pytest.approx(0.7634, abs=1e-3))
    assert wilson_interval(0, 0) is None


def test_cohens_kappa() -> None:
    assert cohens_kappa([(S, S), (T, T), (R, R)]) == pytest.approx(1.0)
    # Always answering the majority class agrees often but carries no information.
    lazy = [(S, S)] * 8 + [(T, S), (R, S)]
    assert cohens_kappa(lazy) == pytest.approx(0.0)
    assert cohens_kappa([]) is None


def test_report_counts_errors_guard_and_blind_filter() -> None:
    rows = [
        _row(1, S, S),
        _row(2, T, T),
        _row(3, R, R),
        _row(4, T, R),  # wrongly hidden
        _row(5, S, T, unverified=True),  # guard kept a good job visible
        _row(6, R, T, unverified=True),  # guard cost extra reading
        _row(7, R, S),  # missed reject
        _row(8, S, R, blind=False),  # not blind: excluded by default
    ]
    report = compute_accuracy_report(rows)

    assert report["labels"] == 7 and report["blind_labels"] == 7 and report["all_labels"] == 8
    assert (report["agreement"].count, report["agreement"].total) == (3, 7)
    fr = report["false_reject"]
    assert (fr.count, fr.total) == (1, 4)  # jobs you'd look at: 1, 2, 4, 5
    no_guard = report["false_reject_without_guard"]
    assert (no_guard.count, no_guard.total) == (2, 4)  # job 5 would have been hidden
    mr = report["missed_reject"]
    assert (mr.count, mr.total) == (2, 3)  # jobs 6 and 7 still shown
    assert report["guard"] == {"downgraded": 2, "saved": 1, "extra_reading": 1}
    assert report["confusion"][T][R] == 1
    assert report["enough_data"] is False
    assert [r["job_id"] for r in report["disagreements"]] == [7, 6, 5, 4]

    everything = compute_accuracy_report(rows, blind_only=False)
    assert everything["labels"] == 8
    assert everything["false_reject"].count == 2

    as_json = report_to_json(report)
    assert as_json["false_reject"]["count"] == 1
    assert len(as_json["false_reject"]["ci95"]) == 2


def test_report_splits_by_prompt_version() -> None:
    rows = [_row(1, S, R, prompt="v1"), _row(2, S, S, prompt="v2"), _row(3, T, T, prompt="v2")]
    by_prompt = {p["label"]: p for p in compute_accuracy_report(rows)["by_prompt"]}
    assert by_prompt["v1 / gemini-2.5-flash"]["false_reject"].count == 1
    assert by_prompt["v2 / gemini-2.5-flash"]["agreement"].rate == 1.0
