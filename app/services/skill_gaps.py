"""Aggregate missing keywords across evaluated jobs into a ranked skill-gap report."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import LoadedProfile
from app.services.evaluator import normalize_for_evidence

TIER_KEYS = {
    "Strong Match": "strong",
    "Stretch / Ambiguous": "stretch",
    "Hard Reject": "reject",
}
MIN_JOBS_FOR_TRENDS = 20
MAX_EXAMPLES = 5
_EDGE_CHARS = " \t\r\n\"'`.,;:()[]{}"
# Characters that continue a technical token (so "Go" does not match inside "Google"
# and "C" does not match inside "C++" or "C#").
_TOKEN_CHARS = "a-z0-9+#"


WINDOW_DAYS = {"30": 30, "90": 90, "all": None}


def captured_since_for(window: str, now: datetime | None = None) -> tuple[str, str | None]:
    """Map a window query value to (window, ISO cutoff); unknown values mean 90 days."""
    if window not in WINDOW_DAYS:
        window = "90"
    days = WINDOW_DAYS[window]
    if days is None:
        return window, None
    current = now or datetime.now(UTC)
    return window, (current - timedelta(days=days)).isoformat()


def normalize_keyword(keyword: str) -> str:
    """Case-, width- and whitespace-insensitive key with surrounding punctuation removed."""
    return normalize_for_evidence(keyword).strip(_EDGE_CHARS)


def keyword_in_text(keyword_key: str, normalized_text: str) -> bool:
    """True when the keyword occurs in the text as a whole technical token."""
    if not keyword_key:
        return False
    pattern = rf"(?<![{_TOKEN_CHARS}]){re.escape(keyword_key)}(?![{_TOKEN_CHARS}])"
    return re.search(pattern, normalized_text) is not None


@dataclass(slots=True)
class SkillGap:
    """One missing skill and the jobs that asked for it."""

    key: str
    label: str
    jobs: int = 0
    strong: int = 0
    stretch: int = 0
    reject: int = 0
    applied: int = 0
    example_job_ids: list[int] = field(default_factory=list)
    share: float = 0.0
    _spellings: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.label,
            "jobs": self.jobs,
            "share": self.share,
            "strong": self.strong,
            "stretch": self.stretch,
            "reject": self.reject,
            "applied": self.applied,
            "example_job_ids": self.example_job_ids,
        }


def compute_skill_gaps(
    rows: Iterable[dict[str, Any]],
    loaded_profile: LoadedProfile,
    *,
    include_rejects: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Rank missing keywords by how many evaluated jobs asked for them.

    Each row is one job's latest evaluation: job_id, tier, triage_status,
    cleaned_jd_text and missing_keywords. A keyword is counted at most once per
    job, only if it literally appears in that job's text (the model is told to
    return literal terms but nothing enforced it), and never if it is already a
    skill in the current profile (older evaluations may predate a profile edit).
    Aliases from the profile group spellings such as k8s and Kubernetes.
    """
    skills = loaded_profile.canonical_skills_lower
    aliases = loaded_profile.alias_map_lower
    gaps: dict[str, SkillGap] = {}
    considered = 0
    jobs_with_gaps = 0
    unverified: Counter[str] = Counter()
    already_have: Counter[str] = Counter()

    for row in rows:
        tier_key = TIER_KEYS.get(row.get("tier") or "")
        if tier_key is None or (tier_key == "reject" and not include_rejects):
            continue
        considered += 1
        text = normalize_for_evidence(
            f"{row.get('title') or ''}\n{row.get('cleaned_jd_text') or ''}"
        )
        seen_in_job: set[str] = set()

        for raw in row.get("missing_keywords") or []:
            key = normalize_keyword(str(raw))
            if not key:
                continue
            canonical = aliases.get(key)
            group_key = normalize_keyword(canonical) if canonical else key
            if group_key in skills or key in skills:
                already_have[canonical or str(raw).strip()] += 1
                continue
            if not keyword_in_text(key, text):
                unverified[str(raw).strip()] += 1
                continue
            if group_key in seen_in_job:
                continue
            seen_in_job.add(group_key)

            gap = gaps.get(group_key)
            if gap is None:
                gap = gaps[group_key] = SkillGap(key=group_key, label=canonical or "")
            gap._spellings[str(raw).strip()] += 1
            gap.jobs += 1
            setattr(gap, tier_key, getattr(gap, tier_key) + 1)
            if row.get("triage_status") == "APPLIED":
                gap.applied += 1
            if len(gap.example_job_ids) < MAX_EXAMPLES:
                gap.example_job_ids.append(int(row["job_id"]))

        if seen_in_job:
            jobs_with_gaps += 1

    ranked = sorted(gaps.values(), key=lambda g: (-g.jobs, -g.stretch, g.key))
    for gap in ranked:
        if not gap.label:
            gap.label = gap._spellings.most_common(1)[0][0]
        gap.share = gap.jobs / considered if considered else 0.0

    return {
        "jobs_considered": considered,
        "jobs_with_gaps": jobs_with_gaps,
        "include_rejects": include_rejects,
        "enough_data": considered >= MIN_JOBS_FOR_TRENDS,
        "min_jobs_for_trends": MIN_JOBS_FOR_TRENDS,
        "gaps": ranked[:limit],
        "total_distinct_gaps": len(ranked),
        "unverified_keywords": unverified.most_common(10),
        "already_have_keywords": already_have.most_common(10),
    }
