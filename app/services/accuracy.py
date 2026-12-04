"""Compare the evaluator's tiers with your own labels (pure functions, no I/O)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

TIERS: tuple[str, ...] = ("Strong Match", "Stretch / Ambiguous", "Hard Reject")
WORTH_A_LOOK = frozenset({"Strong Match", "Stretch / Ambiguous"})
REJECT = "Hard Reject"
MIN_LABELS = 30
Z_95 = 1.959963984540054


@dataclass(frozen=True, slots=True)
class Proportion:
    """count / total with a Wilson 95% interval (sensible for small samples and 0 or 100%)."""

    count: int
    total: int

    @property
    def rate(self) -> float | None:
        return self.count / self.total if self.total else None

    @property
    def interval(self) -> tuple[float, float] | None:
        return wilson_interval(self.count, self.total)

    def as_dict(self) -> dict[str, Any]:
        low_high = self.interval
        return {
            "count": self.count,
            "total": self.total,
            "rate": self.rate,
            "ci95": list(low_high) if low_high else None,
        }


def wilson_interval(count: int, total: int, z: float = Z_95) -> tuple[float, float] | None:
    """Wilson score interval for a binomial proportion."""
    if total <= 0:
        return None
    p = count / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def cohens_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Agreement beyond what matching label frequencies would give by chance."""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for human, ai in pairs if human == ai) / n
    expected = sum(
        (sum(1 for h, _ in pairs if h == tier) / n) * (sum(1 for _, a in pairs if a == tier) / n)
        for tier in TIERS
    )
    if expected >= 1:
        return None
    return (observed - expected) / (1 - expected)


def model_tier(row: dict[str, Any]) -> str:
    """What the model said before the evidence guard downgraded an unquoted Hard Reject."""
    return REJECT if row.get("rejection_unverified") else row["ai_tier"]


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pairs = [(r["human_tier"], r["ai_tier"]) for r in rows]
    worth = [r for r in rows if r["human_tier"] in WORTH_A_LOOK]
    yours_reject = [r for r in rows if r["human_tier"] == REJECT]
    return {
        "labels": len(rows),
        "agreement": Proportion(sum(1 for h, a in pairs if h == a), len(pairs)),
        "kappa": cohens_kappa(pairs),
        # Jobs you would look at, but the tool hides as Hard Reject: the costly error.
        "false_reject": Proportion(sum(1 for r in worth if r["ai_tier"] == REJECT), len(worth)),
        # Same, using the model's verdict before the evidence guard.
        "false_reject_without_guard": Proportion(
            sum(1 for r in worth if model_tier(r) == REJECT), len(worth)
        ),
        # Jobs you would skip that the tool still shows: costs reading time only.
        "missed_reject": Proportion(
            sum(1 for r in yours_reject if r["ai_tier"] != REJECT), len(yours_reject)
        ),
    }


def compute_accuracy_report(
    rows: Iterable[dict[str, Any]], *, blind_only: bool = True
) -> dict[str, Any]:
    """Agreement, confusion matrix, error rates, guard effect and disagreements."""
    all_rows = [r for r in rows if r.get("ai_tier") in TIERS and r.get("human_tier") in TIERS]
    blind_count = sum(1 for r in all_rows if r["blind"])
    used = [r for r in all_rows if r["blind"]] if blind_only else all_rows

    confusion = {human: {ai: 0 for ai in TIERS} for human in TIERS}
    for row in used:
        confusion[row["human_tier"]][row["ai_tier"]] += 1

    unverified = [r for r in used if r["rejection_unverified"]]
    by_prompt: dict[str, list[dict[str, Any]]] = {}
    for row in used:
        by_prompt.setdefault(f"{row['prompt_version']} / {row['model']}", []).append(row)

    return {
        **_summary(used),
        "blind_only": blind_only,
        "blind_labels": blind_count,
        "all_labels": len(all_rows),
        "enough_data": len(used) >= MIN_LABELS,
        "min_labels": MIN_LABELS,
        "tiers": TIERS,
        "confusion": confusion,
        "guard": {
            "downgraded": len(unverified),
            # Guard kept a job visible that you would have looked at.
            "saved": sum(1 for r in unverified if r["human_tier"] in WORTH_A_LOOK),
            # Guard showed a job you would have skipped anyway.
            "extra_reading": sum(1 for r in unverified if r["human_tier"] == REJECT),
        },
        "by_prompt": [
            {"label": label, **_summary(group)} for label, group in sorted(by_prompt.items())
        ],
        "disagreements": [r for r in reversed(used) if r["human_tier"] != r["ai_tier"]],
    }


def report_to_json(report: dict[str, Any]) -> dict[str, Any]:
    """Serialize Proportion objects for the JSON API."""

    def convert(value: Any) -> Any:
        if isinstance(value, Proportion):
            return value.as_dict()
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [convert(v) for v in value]
        return value

    return convert(report)
