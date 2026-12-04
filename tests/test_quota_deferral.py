"""Daily quota exhaustion defers jobs to the next reset instead of failing them."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.db.database import DEFAULT_MIGRATIONS_DIR, open_db, run_migrations
from app.db.repositories import JobRepository
from app.services.evaluator import DailyQuotaExceededError, next_quota_reset
from app.services.worker import EvalWorker

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_next_quota_reset_is_next_utc_midnight() -> None:
    assert next_quota_reset(datetime(2026, 12, 5, 23, 59, tzinfo=UTC)) == datetime(
        2026, 12, 6, tzinfo=UTC
    )
    assert next_quota_reset(datetime(2026, 12, 31, 0, 0, tzinfo=UTC)) == datetime(
        2027, 1, 1, tzinfo=UTC
    )


@pytest.mark.asyncio
async def test_quota_exhaustion_defers_without_consuming_retries(tmp_path: Path) -> None:
    profile_path = tmp_path / "base_profile.yaml"
    shutil.copy2(REPO_ROOT / "config" / "base_profile.example.yaml", profile_path)
    settings = Settings(
        app_api_key="test-secret-api-key-1234",
        gemini_api_key="dummy-gemini-key",
        sqlite_path=tmp_path / "data" / "jobs.db",
        cv_blob_dir=tmp_path / "data" / "cv_blobs",
        backup_dir=tmp_path / "data" / "backups",
        profile_path=profile_path,
    )
    db = await open_db(settings.sqlite_path)
    try:
        await run_migrations(db, settings.sqlite_path, DEFAULT_MIGRATIONS_DIR)
        repo = JobRepository(db)
        job_id = await repo.insert_captured_job(
            source="other",
            platform_job_id=None,
            canonical_url="https://ex.com/quota",
            raw_url="https://ex.com/quota",
            company="Quota Ltd",
            title="Junior Backend Engineer",
            cleaned_jd_text="Python FastAPI SQLite role in Hong Kong for junior engineers.",
            jd_sha256="quota-hash",
            extraction_method="cli_batch",
            is_possible_duplicate=False,
            duplicate_of_job_id=None,
        )
        retry_at = datetime.now(UTC) + timedelta(hours=3)

        async def quota_handler(job: dict[str, Any]) -> dict[str, Any]:
            raise DailyQuotaExceededError("Daily evaluation cap reached", retry_at=retry_at)

        worker = EvalWorker(repo, quota_handler, max_retries=3)
        # More attempts than max_retries: a plain failure would be FAILED_PERMANENT by now.
        for _ in range(5):
            await worker._process_job(job_id)

        cur = await db.execute(
            "SELECT eval_status, retry_count, next_retry_at, last_error FROM jobs WHERE id = ?",
            (job_id,),
        )
        row = await cur.fetchone()
        assert row["eval_status"] == "PENDING_RETRY"
        assert row["retry_count"] == 0
        assert datetime.fromisoformat(row["next_retry_at"]) == retry_at
        assert "Daily evaluation cap" in row["last_error"]

        # Not picked up before the reset, picked up after it.
        assert job_id not in await repo.list_due_eval_job_ids()
        after_reset = (retry_at + timedelta(seconds=1)).isoformat()
        assert job_id in await repo.list_due_eval_job_ids(now_iso=after_reset)
    finally:
        await db.close()
