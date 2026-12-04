"""100-JD reproducible batch replay test and HTMX UI CSRF verification."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from app.config import Settings, load_base_profile
from app.db.repositories import JobRepository
from app.main import create_app
from app.services.evaluator import GeminiEvaluator, JDEvalResult

REPO_ROOT = Path(__file__).resolve().parent.parent
API_KEY = "batch-test-api-key-1234"


def _make_settings(tmp_path: Path) -> Settings:
    profile_path = tmp_path / "base_profile.yaml"
    shutil.copy2(REPO_ROOT / "config" / "base_profile.example.yaml", profile_path)
    return Settings(
        app_api_key=API_KEY,
        gemini_api_key="dummy-key",
        llm_max_rpm=10000,
        max_daily_evals=500,
        sqlite_path=tmp_path / "data" / "jobs.db",
        cv_blob_dir=tmp_path / "data" / "cv_blobs",
        backup_dir=tmp_path / "data" / "backups",
        profile_path=profile_path,
    )


async def test_100_jds_batch_replay_zero_unhandled_exceptions(tmp_path: Path) -> None:
    fixtures_path = REPO_ROOT / "tests" / "fixtures" / "jds_100.jsonl"
    assert fixtures_path.is_file()

    settings = _make_settings(tmp_path)
    loaded_profile = load_base_profile(settings.profile_path)

    class DeterministicStubClient:
        async def create_with_completion(self, **kwargs: Any):
            user_msg = kwargs["messages"][1]["content"]
            if "5+ years" in user_msg or "Mandarin" in user_msg:
                parsed = JDEvalResult(
                    tier="Hard Reject",
                    rejection_reason="Requires 5+ years experience or fluent Mandarin.",
                    rejection_evidence="Requires 5+ years Python/Go and fluent Mandarin.",
                    matched_skills=["Python"],
                    missing_keywords=["Kubernetes"],
                )
            elif "React" in user_msg:
                parsed = JDEvalResult(
                    tier="Stretch / Ambiguous",
                    matched_skills=["Python", "JavaScript"],
                    missing_keywords=["React"],
                )
            else:
                parsed = JDEvalResult(
                    tier="Strong Match",
                    matched_skills=["Python", "FastAPI", "Docker"],
                    missing_keywords=[],
                )
            raw = SimpleNamespace(
                usage_metadata=SimpleNamespace(prompt_token_count=300, candidates_token_count=60)
            )
            return parsed, raw

    stub_client = DeterministicStubClient()
    app_ref: dict[str, Any] = {}

    async def stub_handler(job: dict[str, Any]) -> dict[str, Any]:
        evaluator = GeminiEvaluator(
            settings=settings,
            loaded_profile=loaded_profile,
            repo=JobRepository(app_ref["app"].state.db),
            client=stub_client,
        )
        return await evaluator.evaluate_job(job)

    app = create_app(settings=settings, eval_handler=stub_handler)
    app_ref["app"] = app
    headers = {"X-API-Key": API_KEY}

    import json

    records = [
        json.loads(line)
        for line in fixtures_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 100

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            queued_count = 0
            exact_dup_count = 0
            for rec in records:
                resp = await client.post("/api/jobs/capture", json=rec, headers=headers)
                assert resp.status_code in (200, 202)
                if resp.status_code == 202:
                    queued_count += 1
                else:
                    exact_dup_count += 1

            assert exact_dup_count >= 5
            assert queued_count >= 90

            # Poll until all queued jobs complete evaluation.
            for _ in range(80):
                list_resp = await client.get("/api/jobs", params={"limit": 200})
                assert list_resp.status_code == 200
                items = list_resp.json()["items"]
                pending = [i for i in items if i["eval_status"] in ("CAPTURED", "EVALUATING")]
                if not pending:
                    break
                await asyncio.sleep(0.05)

            final_resp = await client.get("/api/jobs", params={"limit": 200})
            final_items = final_resp.json()["items"]
            assert len(final_items) == queued_count
            assert all(item["eval_status"] == "EVALUATED" for item in final_items)
            rejects = [item for item in final_items if item["eval_tier"] == "Hard Reject"]
            assert rejects, "fixture rejects should survive the evidence check"
            assert all(item["eval_rejection_evidence"] for item in rejects)
            assert not any(item["eval_rejection_unverified"] for item in final_items)


async def test_ui_renders_and_enforces_csrf_without_leaking_api_key(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            home = await client.get("/")
            assert home.status_code == 200
            assert API_KEY not in home.text
            assert "X-CSRF-Token" in home.text

            # Capture a job via API, then verify UI detail + CSRF block + CSRF allow.
            cap = await client.post(
                "/api/jobs/capture",
                headers={"X-API-Key": API_KEY},
                json={
                    "source": "jobsdb",
                    "raw_url": "https://hk.jobsdb.com/job/555111",
                    "company": "Kowloon Systems",
                    "title": "Junior Python Engineer",
                    "cleaned_text": "Python FastAPI SQLite role in Hong Kong.",
                    "extraction_method": "json_ld",
                },
            )
            job_id = cap.json()["job_id"]

            detail = await client.get(f"/ui/jobs/{job_id}")
            assert detail.status_code == 200
            assert "Kowloon Systems" in detail.text

            # Missing X-CSRF-Token returns 403 Forbidden.
            no_csrf = await client.post(
                f"/ui/jobs/{job_id}/triage",
                data={"triage_status": "SHORTLISTED"},
            )
            assert no_csrf.status_code == 403

            # Disallowed Origin returns 403 Forbidden even with CSRF token.
            bad_origin = await client.post(
                f"/ui/jobs/{job_id}/triage",
                headers={
                    "X-CSRF-Token": app.state.ui_csrf_token,
                    "Origin": "https://evil.example.com",
                },
                data={"triage_status": "SHORTLISTED"},
            )
            assert bad_origin.status_code == 403

            # Valid CSRF + loopback origin updates triage status.
            ok_ui = await client.post(
                f"/ui/jobs/{job_id}/triage",
                headers={
                    "X-CSRF-Token": app.state.ui_csrf_token,
                    "Origin": "http://127.0.0.1:8000",
                    "HX-Request": "true",
                },
                data={"triage_status": "SHORTLISTED"},
            )
            assert ok_ui.status_code == 200
            assert "SHORTLISTED" in ok_ui.text
