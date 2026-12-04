"""Tests for URL canonicalization, full-text hashing, and Seniority-Guarded fuzzy dedup."""

from __future__ import annotations

from app.services.dedup import (
    canonicalize_url,
    clean_and_hash_jd,
    detect_fuzzy_duplicate,
    extract_seniority_tier,
)


def test_linkedin_url_canonicalization_merges_search_and_view_routes() -> None:
    view_res = canonicalize_url("https://www.linkedin.com/jobs/view/4012345678/?trk=public_jobs")
    search_res = canonicalize_url(
        "https://www.linkedin.com/jobs/search/?currentJobId=4012345678&refId=abc&eBP=xyz"
    )
    assert view_res == search_res
    assert view_res.source == "linkedin"
    assert view_res.platform_job_id == "4012345678"
    assert view_res.canonical_url == "https://www.linkedin.com/jobs/view/4012345678"


def test_jobsdb_and_indeed_canonicalization() -> None:
    jobsdb_a = canonicalize_url("https://hk.jobsdb.com/job/78901234?type=standout&sol=123")
    jobsdb_b = canonicalize_url("https://hk.jobsdb.com/hk/en/job/78901234/")
    assert jobsdb_a == jobsdb_b
    assert jobsdb_a.source == "jobsdb"
    assert jobsdb_a.platform_job_id == "78901234"

    indeed_a = canonicalize_url("https://hk.indeed.com/viewjob?jk=a1b2c3d4&tk=999")
    indeed_b = canonicalize_url("https://hk.indeed.com/rc/clk?jk=a1b2c3d4&from=serp")
    assert indeed_a == indeed_b
    assert indeed_a.source == "indeed"
    assert indeed_a.platform_job_id == "a1b2c3d4"


def test_generic_url_strips_utm_and_sorts_query_params() -> None:
    res = canonicalize_url("https://careers.example.com/roles/?b=2&utm_source=x&a=1#apply")
    assert res.source == "other"
    assert res.platform_job_id is None
    assert res.canonical_url == "https://careers.example.com/roles?a=1&b=2"


def test_clean_and_hash_jd_normalizes_whitespace() -> None:
    text_a, hash_a = clean_and_hash_jd("  Backend   Engineer \r\n\r\n\r\n Python  ")
    text_b, hash_b = clean_and_hash_jd("Backend Engineer\n\nPython")
    assert text_a == text_b
    assert hash_a == hash_b


def test_fuzzy_duplicate_and_seniority_guard() -> None:
    candidates = [
        {
            "id": 42,
            "company": "Acme Tech Limited",
            "title": "Software Engineer, Backend (Hong Kong)",
        }
    ]
    assert detect_fuzzy_duplicate("Acme Tech Ltd", "Backend Software Engineer", candidates) == 42
    # Senior vs unspecified must NOT be flagged as duplicate.
    assert (
        detect_fuzzy_duplicate("Acme Tech Ltd", "Senior Backend Software Engineer", candidates)
        is None
    )
    assert extract_seniority_tier("Junior Backend Developer") == "junior"
    assert extract_seniority_tier("Staff Platform Engineer") == "lead"
