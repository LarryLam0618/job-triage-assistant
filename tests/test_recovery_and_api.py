"""Integration tests for REST endpoints, auth, CV upload, and startup crash recovery."""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db.database import DEFAULT_MIGRATIONS_DIR, open_db, run_migrations
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
API_KEY = "test-secret-api-key-1234"


def _make_settings(tmp_path: Path) -> Settings:
    profile_path = tmp_path / "base_profile.yaml"
    shutil.copy2(REPO_ROOT / "config" / "base_profile.example.yaml", profile_path)
    return Settings(
        app_api_key=API_KEY,
        gemini_api_key="dummy-gemini-key",
        sqlite_path=tmp_path / "data" / "jobs.db",
        cv_blob_dir=tmp_path / "data" / "cv_blobs",
        backup_dir=tmp_path / "data" / "backups",
        profile_path=profile_path,
    )


async def _stub_eval_success(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "was_truncated": False,
        "profile_sha256": "stub_profile_sha",
        "prompt_version": "v1",
        "provider": "gemini",
        "model": "gemini-2.5-flash",
        "tier": "Strong Match",
        "rejection_reason": None,
        "matched_skills": ["Python", "FastAPI"],
        "filtered_out_skills": [],
        "missing_keywords": [],
        "bullet_suggestions": [],
        "grounding_warning": False,
        "input_tokens": 100,
        "output_tokens": 50,
        "latency_ms": 25,
    }


async def test_capture_dedup_auth_and_cv_upload_flow(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path), eval_handler=_stub_eval_success)
    headers = {"X-API-Key": API_KEY}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == 200
            assert health_resp.json()["status"] == "ok"

            # Missing API key rejected.
            unauth = await client.post(
                "/api/jobs/capture",
                json={
                    "source": "linkedin",
                    "raw_url": "https://www.linkedin.com/jobs/view/111",
                    "cleaned_text": "Python FastAPI backend role in Hong Kong.",
                },
            )
            assert unauth.status_code == 401

            # Initial capture succeeds with 202 Accepted.
            cap1 = await client.post(
                "/api/jobs/capture",
                headers=headers,
                json={
                    "source": "linkedin",
                    "raw_url": "https://www.linkedin.com/jobs/view/111/?trk=feed",
                    "company": "Harbour Tech Limited",
                    "title": "Backend Software Engineer",
                    "cleaned_text": "Looking for Python and FastAPI developer with 1-2 years exp.",
                    "extraction_method": "json_ld",
                },
            )
            assert cap1.status_code == 202
            body1 = cap1.json()
            assert body1["duplicate_status"] == "new"
            job_id = body1["job_id"]

            # Re-capture via search currentJobId URL returns 200 exact_duplicate.
            cap_dup = await client.post(
                "/api/jobs/capture",
                headers=headers,
                json={
                    "source": "linkedin",
                    "raw_url": "https://www.linkedin.com/jobs/search/?currentJobId=111",
                    "cleaned_text": "Looking for Python and FastAPI developer with 1-2 years exp.",
                    "extraction_method": "selector",
                },
            )
            assert cap_dup.status_code == 200
            assert cap_dup.json()["duplicate_status"] == "exact_duplicate"
            assert cap_dup.json()["job_id"] == job_id

            # Cross-board same role triggers Layer 2 possible_duplicate.
            cap_fuzzy = await client.post(
                "/api/jobs/capture",
                headers=headers,
                json={
                    "source": "indeed",
                    "raw_url": "https://hk.indeed.com/viewjob?jk=xyz999",
                    "company": "Harbour Tech Ltd",
                    "title": "Software Engineer, Backend (Hong Kong)",
                    "cleaned_text": "Different wording but same Harbour Tech backend role.",
                    "extraction_method": "selector",
                },
            )
            assert cap_fuzzy.status_code == 202
            assert cap_fuzzy.json()["duplicate_status"] == "possible_duplicate"
            assert cap_fuzzy.json()["duplicate_of_job_id"] == job_id

            # Allow worker loop to finish evaluating queued jobs.
            await asyncio.sleep(0.1)
            detail = await client.get(f"/api/jobs/{job_id}")
            assert detail.status_code == 200
            assert detail.json()["eval_status"] == "EVALUATED"
            assert detail.json()["evaluation"]["tier"] == "Strong Match"

            # Reject non-PDF upload and oversized PDF.
            bad_pdf = await client.post(
                "/api/cv/upload",
                headers=headers,
                files={"file": ("notes.txt", b"not a pdf", "text/plain")},
            )
            assert bad_pdf.status_code == 400

            huge_pdf = await client.post(
                "/api/cv/upload",
                headers=headers,
                files={"file": ("big.pdf", b"%PDF-" + b"0" * (5 * 1024 * 1024), "application/pdf")},
            )
            assert huge_pdf.status_code == 413

            # Valid PDF upload + idempotent duplicate hash + APPLIED triage binding.
            pdf_bytes = b"%PDF-1.4\n%sample cv content\n"
            up1 = await client.post(
                "/api/cv/upload",
                headers=headers,
                files={"file": ("CV_Backend.pdf", pdf_bytes, "application/pdf")},
            )
            assert up1.status_code == 201
            cv_sha = up1.json()["sha256"]

            up2 = await client.post(
                "/api/cv/upload",
                headers=headers,
                files={"file": ("CV_Backend_copy.pdf", pdf_bytes, "application/pdf")},
            )
            assert up2.status_code == 200
            assert up2.json()["duplicate"] is True

            # APPLIED without cv_sha256 returns 409 Conflict.
            bad_triage = await client.patch(
                f"/api/jobs/{job_id}/triage",
                headers=headers,
                json={"triage_status": "APPLIED"},
            )
            assert bad_triage.status_code == 409

            good_triage = await client.patch(
                f"/api/jobs/{job_id}/triage",
                headers=headers,
                json={
                    "triage_status": "APPLIED",
                    "cv_sha256": cv_sha,
                    "notes": "Submitted via LinkedIn",
                },
            )
            assert good_triage.status_code == 200
            assert good_triage.json()["triage_status"] == "APPLIED"
            assert good_triage.json()["application"]["cv_sha256"] == cv_sha

            dl = await client.get(f"/api/cv/{cv_sha}/download")
            assert dl.status_code == 200
            assert dl.content == pdf_bytes


async def test_startup_crash_recovery_and_permanent_failure_retry(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = await open_db(settings.sqlite_path)
    now = datetime.now(UTC)
    past_iso = (now - timedelta(minutes=5)).isoformat()
    future_iso = (now + timedelta(minutes=30)).isoformat()
    try:
        await run_migrations(db, settings.sqlite_path, DEFAULT_MIGRATIONS_DIR)
        # Seed: 1 EVALUATING (interrupted), 1 CAPTURED, 1 due PENDING_RETRY, 1 future PENDING_RETRY.
        rows = [
            (
                "other",
                None,
                "https://ex.com/1",
                "https://ex.com/1",
                "jd one text content",
                "h1",
                "EVALUATING",
                None,
                0,
            ),
            (
                "other",
                None,
                "https://ex.com/2",
                "https://ex.com/2",
                "jd two text content",
                "h2",
                "CAPTURED",
                None,
                0,
            ),
            (
                "other",
                None,
                "https://ex.com/3",
                "https://ex.com/3",
                "jd three text content",
                "h3",
                "PENDING_RETRY",
                past_iso,
                1,
            ),
            (
                "other",
                None,
                "https://ex.com/4",
                "https://ex.com/4",
                "jd four text content",
                "h4",
                "PENDING_RETRY",
                future_iso,
                1,
            ),
        ]
        for r in rows:
            await db.execute(
                """
                INSERT INTO jobs (
                    source, platform_job_id, canonical_url, raw_url,
                    cleaned_jd_text, jd_sha256, extraction_method,
                    eval_status, next_retry_at, retry_count, captured_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'cli_batch', ?, ?, ?, ?, ?)
                """,
                (*r, past_iso, past_iso),
            )
        await db.commit()
    finally:
        await db.close()

    # Boot app with failing handler on job 1/2/3 to test recovery + retry_count -> FAILED_PERMANENT.
    async def failing_handler(job: dict[str, Any]) -> dict[str, Any]:
        if job["id"] == 1:
            raise RuntimeError("simulated timeout")
        return await _stub_eval_success(job)

    app = create_app(settings=settings, eval_handler=failing_handler)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.15)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            j1 = (await client.get("/api/jobs/1")).json()
            j2 = (await client.get("/api/jobs/2")).json()
            j3 = (await client.get("/api/jobs/3")).json()
            j4 = (await client.get("/api/jobs/4")).json()

            # Job 1 reset from EVALUATING -> PENDING_RETRY and ran once, incrementing retry_count.
            assert j1["eval_status"] == "PENDING_RETRY"
            assert j1["retry_count"] == 1
            # Job 2 (CAPTURED) and Job 3 (due PENDING_RETRY) were re-enqueued and evaluated.
            assert j2["eval_status"] == "EVALUATED"
            assert j3["eval_status"] == "EVALUATED"
            # Job 4 (future next_retry_at) stayed PENDING_RETRY.
            assert j4["eval_status"] == "PENDING_RETRY"
            assert j4["retry_count"] == 1

            # Force job 1 to FAILED_PERMANENT by exhausting retries, then manually retry + dismiss.
            await app.state.repo.mark_retry_or_failed(1, "err2", max_retries=3)
            status_after_3 = await app.state.repo.mark_retry_or_failed(1, "err3", max_retries=3)
            assert status_after_3 == "FAILED_PERMANENT"

            # Orthogonal triage works even while FAILED_PERMANENT.
            dismiss_resp = await client.patch(
                "/api/jobs/1/triage",
                headers={"X-API-Key": API_KEY},
                json={"triage_status": "DISMISSED"},
            )
            assert dismiss_resp.status_code == 200
            assert dismiss_resp.json()["triage_status"] == "DISMISSED"

            # Manual retry on FAILED_PERMANENT returns 202; retry on EVALUATED returns 409.
            retry_ok = await client.post("/api/jobs/1/retry", headers={"X-API-Key": API_KEY})
            assert retry_ok.status_code == 202
            retry_conflict = await client.post("/api/jobs/2/retry", headers={"X-API-Key": API_KEY})
            assert retry_conflict.status_code == 409


@pytest.mark.asyncio
async def test_retry_route_returns_404_for_missing_job(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path), eval_handler=_stub_eval_success)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            resp = await client.post("/api/jobs/9999/retry", headers={"X-API-Key": API_KEY})
            assert resp.status_code == 404


async def test_unverified_reject_is_stored_and_rendered(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, eval_handler=_stub_eval_success)
    async with app.router.lifespan_context(app):
        repo = app.state.repo
        job_id = await repo.insert_captured_job(
            source="other",
            platform_job_id=None,
            canonical_url="https://ex.com/unverified",
            raw_url="https://ex.com/unverified",
            company="Quote Ltd",
            title="Backend Engineer",
            cleaned_jd_text="Python role. 3+ years preferred.",
            jd_sha256="unverified-hash",
            extraction_method="cli_batch",
            is_possible_duplicate=False,
            duplicate_of_job_id=None,
        )
        payload = await _stub_eval_success({})
        payload.update(
            tier="Stretch / Ambiguous",
            rejection_reason="Requires 5+ years.",
            rejection_evidence="Requires 5+ years of Python",
            rejection_unverified=True,
        )
        await repo.save_evaluation_success(job_id=job_id, **payload)

        detail = await repo.get_job_detail(job_id)
        assert detail["evaluation"]["rejection_unverified"] is True
        assert detail["evaluation"]["rejection_evidence"] == "Requires 5+ years of Python"
        items, _ = await repo.list_jobs()
        row = next(item for item in items if item["id"] == job_id)
        assert row["eval_rejection_unverified"] is True

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            inbox = await c.get("/")
            page = await c.get(f"/ui/jobs/{job_id}")
        assert "UNVERIFIED_REJECT" in inbox.text
        assert "UNVERIFIED_REJECT" in page.text
        assert "not found in posting" in page.text


async def test_outcome_events_api_ui_and_report(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, eval_handler=_stub_eval_success)
    async with app.router.lifespan_context(app):
        repo = app.state.repo
        ids = []
        for n in (1, 2):
            ids.append(
                await repo.insert_captured_job(
                    source="jobsdb",
                    platform_job_id=f"o{n}",
                    canonical_url=f"https://hk.jobsdb.com/job/o{n}",
                    raw_url=f"https://hk.jobsdb.com/job/o{n}",
                    company="Outcome Ltd",
                    title=f"Backend Engineer {n}",
                    cleaned_jd_text="Python FastAPI role in Hong Kong for junior engineers.",
                    jd_sha256=f"outcome-{n}",
                    extraction_method="cli_batch",
                    is_possible_duplicate=False,
                    duplicate_of_job_id=None,
                )
            )
        applied_id, not_applied_id = ids
        await repo.upsert_cv_blob(
            sha256="c" * 64,
            original_filename="cv_backend_v2.pdf",
            size_bytes=1234,
            storage_path=str(tmp_path / "cv.pdf"),
        )
        await repo.update_triage_status(applied_id, "APPLIED", cv_sha256="c" * 64)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            api_headers = {"X-API-Key": API_KEY}
            # Auth required, applied job required, future dates rejected.
            assert (
                await c.post(f"/api/jobs/{applied_id}/events", json={"stage": "SCREEN"})
            ).status_code == 401
            conflict = await c.post(
                f"/api/jobs/{not_applied_id}/events", json={"stage": "SCREEN"}, headers=api_headers
            )
            assert conflict.status_code == 409
            future = await c.post(
                f"/api/jobs/{applied_id}/events",
                json={"stage": "SCREEN", "occurred_on": "2999-01-01"},
                headers=api_headers,
            )
            assert future.status_code == 422

            created = await c.post(
                f"/api/jobs/{applied_id}/events",
                json={"stage": "SCREEN", "notes": "HR call"},
                headers=api_headers,
            )
            assert created.status_code == 201
            screen_id = created.json()["id"]

            # UI logging needs the CSRF token and asks HTMX to refresh.
            ui_headers = {"X-CSRF-Token": app.state.ui_csrf_token, "HX-Request": "true"}
            assert (
                await c.post(f"/ui/jobs/{applied_id}/events", data={"stage": "INTERVIEW"})
            ).status_code == 403
            ui_add = await c.post(
                f"/ui/jobs/{applied_id}/events", data={"stage": "INTERVIEW"}, headers=ui_headers
            )
            assert ui_add.status_code == 204
            assert ui_add.headers["HX-Refresh"] == "true"

            detail = await c.get(f"/ui/jobs/{applied_id}")
            assert "Outcome: Interview" in detail.text
            assert "HR call" in detail.text
            inbox = await c.get("/?tab=applied")
            assert "badge-progress" in inbox.text and ">Interview<" in inbox.text

            report = (await c.get("/api/outcomes")).json()
            assert report["overall"]["applied"] == 1
            assert report["overall"]["interviews"] == 1
            assert report["by_cv"][0]["label"].startswith("cv_backend_v2.pdf")
            assert report["by_cv"][0]["enough_data"] is False

            page = await c.get("/ui/outcomes")
            assert page.status_code == 200
            assert "Reached interview" in page.text
            assert "too few to compare" in page.text

            # Deleting a mistaken event updates the current stage.
            deleted = await c.delete(
                f"/api/jobs/{applied_id}/events/{screen_id}", headers=api_headers
            )
            assert deleted.status_code == 204
            events = await repo.list_application_events(applied_id)
            assert [e["stage"] for e in events] == ["INTERVIEW"]
            missing = await c.delete(
                f"/api/jobs/{applied_id}/events/{screen_id}", headers=api_headers
            )
            assert missing.status_code == 404


async def test_skill_gaps_api_and_page(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, eval_handler=_stub_eval_success)
    async with app.router.lifespan_context(app):
        repo = app.state.repo
        for n, (text, missing) in enumerate(
            [
                ("Python with Kubernetes and Terraform.", ["Kubernetes", "Terraform"]),
                ("FastAPI on k8s.", ["k8s"]),
                ("Python role.", ["Rust"]),  # not in text -> unverified
            ],
            start=1,
        ):
            job_id = await repo.insert_captured_job(
                source="jobsdb",
                platform_job_id=f"g{n}",
                canonical_url=f"https://hk.jobsdb.com/job/g{n}",
                raw_url=f"https://hk.jobsdb.com/job/g{n}",
                company="Gap Ltd",
                title="Backend Engineer",
                cleaned_jd_text=text,
                jd_sha256=f"gap-{n}",
                extraction_method="cli_batch",
                is_possible_duplicate=False,
                duplicate_of_job_id=None,
            )
            await repo.mark_evaluating(job_id)
            payload = await _stub_eval_success({})
            payload.update(tier="Stretch / Ambiguous", missing_keywords=missing)
            await repo.save_evaluation_success(job_id=job_id, **payload)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            data = (await c.get("/api/skills/gaps?window=all")).json()
            assert data["jobs_considered"] == 3
            assert [(g["keyword"], g["jobs"]) for g in data["gaps"]] == [
                ("Kubernetes", 2),
                ("Terraform", 1),
            ]
            assert data["unverified_keywords"] == [["Rust", 1]]

            page = await c.get("/ui/skills?window=all")
            assert page.status_code == 200
            assert "Kubernetes" in page.text and "Only 3 jobs so far" in page.text
            assert 'href="/ui/skills"' in page.text  # nav link


async def test_blind_label_queue_and_accuracy(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, eval_handler=_stub_eval_success)
    async with app.router.lifespan_context(app):
        repo = app.state.repo
        job_ids = []
        for n, ai_tier in enumerate(["Strong Match", "Hard Reject", "Stretch / Ambiguous"], 1):
            job_id = await repo.insert_captured_job(
                source="jobsdb",
                platform_job_id=f"l{n}",
                canonical_url=f"https://hk.jobsdb.com/job/l{n}",
                raw_url=f"https://hk.jobsdb.com/job/l{n}",
                company="Label Ltd",
                title=f"Engineer {n}",
                cleaned_jd_text=f"Posting number {n}: Python backend role.",
                jd_sha256=f"label-{n}",
                extraction_method="cli_batch",
                is_possible_duplicate=False,
                duplicate_of_job_id=None,
            )
            await repo.mark_evaluating(job_id)
            payload = await _stub_eval_success({})
            payload.update(tier=ai_tier, rejection_reason="x" if ai_tier == "Hard Reject" else None)
            await repo.save_evaluation_success(job_id=job_id, **payload)
            job_ids.append(job_id)
        unevaluated = await repo.insert_captured_job(
            source="jobsdb",
            platform_job_id="l9",
            canonical_url="https://hk.jobsdb.com/job/l9",
            raw_url="https://hk.jobsdb.com/job/l9",
            company="Label Ltd",
            title="Not evaluated",
            cleaned_jd_text="Waiting for evaluation.",
            jd_sha256="label-9",
            extraction_method="cli_batch",
            is_possible_duplicate=False,
            duplicate_of_job_id=None,
        )
        first, second, third = job_ids

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            queue = await c.get("/ui/labels")
            assert "Posting number 1" in queue.text
            assert "3 evaluated jobs not labeled yet" in queue.text
            # The AI verdict must not leak into the blind queue.
            body = queue.text.split("<main>", 1)[1]
            for verdict in (
                "badge-strong",
                "badge-stretch",
                "badge-reject",
                "Matched:",
                "Reject reason",
            ):
                assert verdict not in body

            ui_headers = {"X-CSRF-Token": app.state.ui_csrf_token, "HX-Request": "true"}
            saved = await c.post(
                f"/ui/jobs/{first}/label",
                data={"tier": "Strong Match", "blind": "1"},
                headers=ui_headers,
            )
            assert saved.status_code == 204
            assert saved.headers["HX-Redirect"] == f"/ui/labels?after={first}"
            nxt = await c.get(saved.headers["HX-Redirect"])
            assert "Posting number 2" in nxt.text

            api_headers = {"X-API-Key": API_KEY}
            put = await c.put(
                f"/api/jobs/{second}/label",
                json={"tier": "Stretch / Ambiguous", "blind": True, "notes": "3 yrs is soft"},
                headers=api_headers,
            )
            assert put.status_code == 200
            assert (
                await c.put(
                    f"/api/jobs/{unevaluated}/label",
                    json={"tier": "Strong Match"},
                    headers=api_headers,
                )
            ).status_code == 409
            # Label from the detail page counts as non-blind.
            await c.post(
                f"/ui/jobs/{third}/label", data={"tier": "Hard Reject"}, headers=ui_headers
            )

            acc = (await c.get("/api/accuracy")).json()
            assert acc["labels"] == 2 and acc["all_labels"] == 3
            assert acc["false_reject"]["count"] == 1  # job 2: you'd look, AI hid it
            assert acc["agreement"]["count"] == 1
            assert (await c.get("/api/accuracy?blind_only=false")).json()["labels"] == 3

            page = await c.get("/ui/accuracy")
            assert "Wrongly hidden" in page.text and "wrongly hidden</span>" in page.text
            assert "3 yrs is soft" in page.text
            detail = await c.get(f"/ui/jobs/{third}")
            assert "seen AI verdict" in detail.text and "disagrees with AI" in detail.text

            done = await c.get(f"/ui/labels?after={second}")
            assert "Nothing left to label" in done.text

            assert (
                await c.delete(f"/api/jobs/{second}/label", headers=api_headers)
            ).status_code == 204
            assert (await repo.get_human_label(second)) is None
