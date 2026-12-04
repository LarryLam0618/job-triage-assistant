"""Tests for SQLite WAL configuration, schema constraints, and migrations."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from app.db.database import DEFAULT_MIGRATIONS_DIR, open_db, run_migrations

TS = "2026-12-04T00:00:00Z"


async def test_open_db_and_initial_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.db"
    backup_dir = tmp_path / "backups"

    db = await open_db(db_path)
    try:
        version = await run_migrations(db, db_path, DEFAULT_MIGRATIONS_DIR, backup_dir)
        assert version == 2

        # Re-running is idempotent and does not create unnecessary backups.
        version_again = await run_migrations(db, db_path, DEFAULT_MIGRATIONS_DIR, backup_dir)
        assert version_again == 2
        assert not backup_dir.exists()

        mode_row = await (await db.execute("PRAGMA journal_mode;")).fetchone()
        fk_row = await (await db.execute("PRAGMA foreign_keys;")).fetchone()
        timeout_row = await (await db.execute("PRAGMA busy_timeout;")).fetchone()
        assert mode_row[0].lower() == "wal"
        assert fk_row[0] == 1
        assert timeout_row[0] == 5000

        tables = await (
            await db.execute("SELECT name FROM sqlite_master WHERE type='table';")
        ).fetchall()
        table_names = {row["name"] for row in tables}
        assert {"jobs", "evaluations", "cv_blobs", "job_applications"} <= table_names
    finally:
        await db.close()


async def test_migration_creates_backup_before_upgrading(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.db"
    backup_dir = tmp_path / "backups"
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    shutil.copy2(DEFAULT_MIGRATIONS_DIR / "001_init.sql", migrations_dir / "001_init.sql")

    db = await open_db(db_path)
    try:
        assert await run_migrations(db, db_path, migrations_dir, backup_dir) == 1

        (migrations_dir / "002_add_notes.sql").write_text(
            "ALTER TABLE jobs ADD COLUMN internal_note TEXT;\n", encoding="utf-8"
        )
        assert await run_migrations(db, db_path, migrations_dir, backup_dir) == 2

        backups = list(backup_dir.glob("jobs_pre_migration_*.db"))
        assert len(backups) == 1
    finally:
        await db.close()


async def test_schema_unique_and_check_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.db"
    db = await open_db(db_path)
    insert_sql = """
        INSERT INTO jobs (
            source, platform_job_id, canonical_url, raw_url,
            cleaned_jd_text, jd_sha256, extraction_method, captured_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    try:
        await run_migrations(db, db_path, DEFAULT_MIGRATIONS_DIR)

        await db.execute(
            insert_sql,
            (
                "linkedin",
                "123",
                "https://linkedin.com/jobs/view/123",
                "https://linkedin.com/jobs/view/123",
                "jd1",
                "h1",
                "json_ld",
                TS,
                TS,
            ),
        )
        await db.commit()

        # Duplicate (source, platform_job_id) with different URL must fail.
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                insert_sql,
                (
                    "linkedin",
                    "123",
                    "https://linkedin.com/jobs/view/123-alt",
                    "https://linkedin.com/jobs/view/123",
                    "jd1",
                    "h1",
                    "json_ld",
                    TS,
                    TS,
                ),
            )

        # Multiple NULL platform_job_id rows with distinct canonical_url must succeed.
        for idx in (1, 2):
            await db.execute(
                insert_sql,
                (
                    "other",
                    None,
                    f"https://example.com/job/{idx}",
                    f"https://example.com/job/{idx}",
                    "jd",
                    f"h_{idx}",
                    "selection",
                    TS,
                    TS,
                ),
            )

        # Invalid eval_status must fail CHECK constraint.
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                """
                INSERT INTO jobs (
                    source, platform_job_id, canonical_url, raw_url,
                    cleaned_jd_text, jd_sha256, extraction_method,
                    eval_status, captured_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "other",
                    "999",
                    "https://example.com/job/999",
                    "https://example.com/job/999",
                    "jd",
                    "h999",
                    "selection",
                    "INVALID_STATE",
                    TS,
                    TS,
                ),
            )
    finally:
        await db.close()
