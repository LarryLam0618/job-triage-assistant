"""URL canonicalization, full-text hashing, and Seniority-Guarded fuzzy deduplication."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from rapidfuzz import fuzz

_COMMON_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
        "ref",
        "refid",
        "trk",
        "trackingid",
        "ebp",
        "lipi",
        "midtoken",
        "otptoken",
        "sol",
        "type",
        "tk",
        "from",
        "vjs",
        "advn",
    }
)

_LINKEDIN_VIEW_RE = re.compile(r"/jobs/view/(\d+)")
_JOBSDB_JOB_RE = re.compile(r"/job/(\d+)")
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(limited|ltd|inc|llc|pte|corp|corporation|co|hong kong|hk)\b",
    re.IGNORECASE,
)
_LOCATION_TAG_RE = re.compile(
    r"(\([^)]*(hong kong|remote|hybrid|onsite|hk)[^)]*\)|-\s*(hong kong|remote|hybrid|hk)\b)",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[^\w\s]+")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

_SENIORITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lead", re.compile(r"\b(lead|staff|principal|architect|manager|head)\b", re.IGNORECASE)),
    ("senior", re.compile(r"\b(senior|sr\.?)\b", re.IGNORECASE)),
    ("mid", re.compile(r"\b(mid[\s-]*level|intermediate)\b", re.IGNORECASE)),
    ("junior", re.compile(r"\b(junior|jr\.?|entry[\s-]*level|associate)\b", re.IGNORECASE)),
    ("intern", re.compile(r"\b(intern|internship|trainee|graduate)\b", re.IGNORECASE)),
)


@dataclass(frozen=True, slots=True)
class CanonicalResult:
    """Canonicalized job source, extracted platform ID, and normalized URL."""

    source: str
    platform_job_id: str | None
    canonical_url: str


def _filtered_query(query: str, extra_strip: frozenset[str] = frozenset()) -> str:
    pairs = [
        (k, v)
        for k, v in parse_qsl(query, keep_blank_values=False)
        if k.lower() not in _COMMON_TRACKING_PARAMS
        and not k.lower().startswith("utm_")
        and k.lower() not in extra_strip
    ]
    pairs.sort(key=lambda item: (item[0], item[1]))
    return urlencode(pairs)


def canonicalize_url(raw_url: str, source_hint: str | None = None) -> CanonicalResult:
    """Normalize job portal URLs and extract deterministic platform_job_id values."""
    parts = urlsplit(raw_url.strip())
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    query_dict = dict(parse_qsl(parts.query, keep_blank_values=False))

    if netloc.endswith("linkedin.com"):
        match = _LINKEDIN_VIEW_RE.search(path)
        job_id = match.group(1) if match else query_dict.get("currentJobId")
        if job_id and job_id.isdigit():
            return CanonicalResult(
                source="linkedin",
                platform_job_id=job_id,
                canonical_url=f"https://www.linkedin.com/jobs/view/{job_id}",
            )
        clean_q = _filtered_query(parts.query)
        return CanonicalResult(
            source="linkedin",
            platform_job_id=None,
            canonical_url=urlunsplit((scheme, netloc, path, clean_q, "")),
        )

    if netloc.endswith("jobsdb.com"):
        match = _JOBSDB_JOB_RE.search(path)
        job_id = match.group(1) if match else query_dict.get("jobId")
        if job_id and job_id.isdigit():
            return CanonicalResult(
                source="jobsdb",
                platform_job_id=job_id,
                canonical_url=f"https://{netloc}/job/{job_id}",
            )
        clean_q = _filtered_query(parts.query)
        return CanonicalResult(
            source="jobsdb",
            platform_job_id=None,
            canonical_url=urlunsplit((scheme, netloc, path, clean_q, "")),
        )

    if "indeed." in netloc:
        job_id = query_dict.get("jk") or query_dict.get("vjk")
        if job_id:
            return CanonicalResult(
                source="indeed",
                platform_job_id=job_id,
                canonical_url=f"https://{netloc}/viewjob?jk={job_id}",
            )
        clean_q = _filtered_query(parts.query)
        return CanonicalResult(
            source="indeed",
            platform_job_id=None,
            canonical_url=urlunsplit((scheme, netloc, path, clean_q, "")),
        )

    clean_q = _filtered_query(parts.query)
    normalized_source = source_hint if source_hint in ("cli", "other") else "other"
    return CanonicalResult(
        source=normalized_source,
        platform_job_id=None,
        canonical_url=urlunsplit((scheme, netloc, path, clean_q, "")),
    )


def clean_and_hash_jd(raw_text: str) -> tuple[str, str]:
    """Normalize whitespace in extracted JD text and compute full-text SHA-256."""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in normalized.split("\n")]
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()
    jd_sha256 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return cleaned, jd_sha256


def extract_seniority_tier(title: str | None) -> str | None:
    """Extract normalized seniority tier for Seniority Guard duplicate protection."""
    if not title:
        return None
    for tier, pattern in _SENIORITY_PATTERNS:
        if pattern.search(title):
            return tier
    return None


def normalize_company(company: str) -> str:
    """Normalize company name by removing legal suffixes and punctuation."""
    lowered = _LEGAL_SUFFIX_RE.sub(" ", company.lower())
    cleaned = _PUNCT_RE.sub(" ", lowered)
    return " ".join(cleaned.split())


def normalize_title(title: str) -> str:
    """Normalize job title by removing location tags and punctuation."""
    stripped = _LOCATION_TAG_RE.sub(" ", title.lower())
    cleaned = _PUNCT_RE.sub(" ", stripped)
    return " ".join(cleaned.split())


def detect_fuzzy_duplicate(
    company: str | None,
    title: str | None,
    candidates: list[dict[str, Any]],
    threshold: float = 85.0,
) -> int | None:
    """Return candidate job id if company+title match >= threshold and seniority aligns."""
    if not company or not title:
        return None

    norm_company = normalize_company(company)
    norm_title = normalize_title(title)
    if not norm_company or not norm_title:
        return None

    target_tier = extract_seniority_tier(title)
    for candidate in candidates:
        cand_company = candidate.get("company")
        cand_title = candidate.get("title")
        if not cand_company or not cand_title:
            continue

        if extract_seniority_tier(cand_title) != target_tier:
            continue

        company_score = fuzz.token_sort_ratio(norm_company, normalize_company(cand_company))
        if company_score < threshold:
            continue

        title_score = fuzz.token_sort_ratio(norm_title, normalize_title(cand_title))
        if title_score >= threshold:
            return int(candidate["id"])

    return None
