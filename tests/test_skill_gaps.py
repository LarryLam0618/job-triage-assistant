"""Skill-gap ranking: literal verification, alias grouping, profile exclusion."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import load_base_profile
from app.services.skill_gaps import (
    captured_since_for,
    compute_skill_gaps,
    keyword_in_text,
    normalize_keyword,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _profile(tmp_path: Path):
    path = tmp_path / "base_profile.yaml"
    shutil.copy2(REPO_ROOT / "config" / "base_profile.example.yaml", path)
    return load_base_profile(path)


def _row(job_id: int, tier: str, text: str, missing: list[str], **extra: Any) -> dict:
    return {
        "job_id": job_id,
        "title": extra.get("title", "Backend Engineer"),
        "cleaned_jd_text": text,
        "triage_status": extra.get("triage_status", "NEW"),
        "tier": tier,
        "missing_keywords": missing,
    }


def test_keyword_matching_respects_token_boundaries() -> None:
    text = normalize_keyword("Experience with Google Cloud, C++ and Node.js; CI/CD a plus")
    assert keyword_in_text("c++", text)
    assert keyword_in_text("node.js", text)
    assert keyword_in_text("ci/cd", text)
    assert not keyword_in_text("go", text)  # inside "google"
    assert not keyword_in_text("c", text)  # only as part of "c++"
    assert keyword_in_text("net", normalize_keyword("Build services on .NET 8"))
    assert not keyword_in_text("net", normalize_keyword("network engineering"))


def test_ranking_groups_aliases_verifies_text_and_skips_known_skills(tmp_path: Path) -> None:
    profile = _profile(tmp_path)  # skills include Python, Docker; alias k8s -> Kubernetes
    rows = [
        _row(
            1,
            "Stretch / Ambiguous",
            "Deploy on Kubernetes with Terraform.",
            ["Kubernetes", "Terraform", "kubernetes"],
            triage_status="APPLIED",
        ),
        _row(2, "Stretch / Ambiguous", "We run k8s and AWS.", ["k8s", "AWS"]),
        _row(3, "Strong Match", "Python, Docker and AWS Lambda.", ["AWS", "Python", "GraphQL"]),
        _row(4, "Hard Reject", "10 years of Kubernetes leadership.", ["Kubernetes"]),
        _row(5, "Strong Match", "Python only.", []),
    ]
    report = compute_skill_gaps(rows, profile)

    assert report["jobs_considered"] == 4  # Hard Reject excluded by default
    assert report["jobs_with_gaps"] == 3
    gaps = {g.label: g for g in report["gaps"]}
    assert set(gaps) == {"Kubernetes", "AWS", "Terraform"}
    k8s = gaps["Kubernetes"]
    assert (k8s.jobs, k8s.stretch, k8s.strong, k8s.applied) == (2, 2, 0, 1)
    assert k8s.example_job_ids == [1, 2]
    assert gaps["AWS"].jobs == 2 and gaps["AWS"].strong == 1
    assert gaps["Kubernetes"].share == 0.5
    assert [g.label for g in report["gaps"]][:2] == [
        "Kubernetes",
        "AWS",
    ]  # ties: more Stretch first
    assert dict(report["unverified_keywords"]) == {"GraphQL": 1}  # not in job 3's text
    assert dict(report["already_have_keywords"]) == {"Python": 1}
    assert report["enough_data"] is False

    with_rejects = compute_skill_gaps(rows, profile, include_rejects=True)
    k8s_all = next(g for g in with_rejects["gaps"] if g.label == "Kubernetes")
    assert (k8s_all.jobs, k8s_all.reject) == (3, 1)


def test_window_parsing() -> None:
    now = datetime(2026, 12, 5, tzinfo=UTC)
    assert captured_since_for("all", now) == ("all", None)
    assert captured_since_for("30", now) == ("30", "2026-11-05T00:00:00+00:00")
    assert captured_since_for("bogus", now)[0] == "90"
