"""SQLite persistence operations for jobs, evaluations, CV blobs, and applications."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


class JobConflictError(Exception):
    """Raised when an operation conflicts with current job or CV state."""


class ResourceNotFoundError(Exception):
    """Raised when a referenced job or CV blob does not exist."""


class JobRepository:
    """Single-writer repository over the WAL-configured SQLite connection."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    async def find_layer1_duplicate(
        self,
        source: str,
        platform_job_id: str | None,
        canonical_url: str,
    ) -> dict[str, Any] | None:
        """Return existing job row matching exact Layer 1 keys, or None."""
        if platform_job_id is not None:
            cursor = await self.db.execute(
                """
                SELECT id, eval_status, triage_status, extraction_method
                FROM jobs
                WHERE (source = ? AND platform_job_id = ?) OR canonical_url = ?
                LIMIT 1
                """,
                (source, platform_job_id, canonical_url),
            )
        else:
            cursor = await self.db.execute(
                """
                SELECT id, eval_status, triage_status, extraction_method
                FROM jobs
                WHERE canonical_url = ?
                LIMIT 1
                """,
                (canonical_url,),
            )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def find_exact_jd_hash_match(self, jd_sha256: str) -> int | None:
        """Return earliest job id with identical full cleaned JD hash, if any."""
        cursor = await self.db.execute(
            "SELECT id FROM jobs WHERE jd_sha256 = ? ORDER BY id ASC LIMIT 1",
            (jd_sha256,),
        )
        row = await cursor.fetchone()
        return int(row["id"]) if row is not None else None

    async def find_recent_fuzzy_candidates(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return recent jobs with company and title metadata for Layer 2 fuzzy checks."""
        cursor = await self.db.execute(
            """
            SELECT id, company, title
            FROM jobs
            WHERE company IS NOT NULL AND title IS NOT NULL
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def insert_captured_job(
        self,
        *,
        source: str,
        platform_job_id: str | None,
        canonical_url: str,
        raw_url: str,
        company: str | None,
        title: str | None,
        cleaned_jd_text: str,
        jd_sha256: str,
        extraction_method: str,
        is_possible_duplicate: bool,
        duplicate_of_job_id: int | None,
    ) -> int:
        """Insert a newly captured job in CAPTURED state and return its primary key."""
        now = utc_now_iso()
        cursor = await self.db.execute(
            """
            INSERT INTO jobs (
                source, platform_job_id, canonical_url, raw_url,
                company, title, cleaned_jd_text, jd_sha256, extraction_method,
                eval_status, triage_status, is_possible_duplicate, duplicate_of_job_id,
                captured_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'CAPTURED', 'NEW', ?, ?, ?, ?)
            """,
            (
                source,
                platform_job_id,
                canonical_url,
                raw_url,
                company,
                title,
                cleaned_jd_text,
                jd_sha256,
                extraction_method,
                1 if is_possible_duplicate else 0,
                duplicate_of_job_id,
                now,
                now,
            ),
        )
        await self.db.commit()
        return int(cursor.lastrowid)

    async def reset_evaluating_on_boot(self) -> int:
        """Unconditionally reset any interrupted EVALUATING jobs to PENDING_RETRY."""
        now = utc_now_iso()
        cursor = await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = 'PENDING_RETRY',
                next_retry_at = ?,
                updated_at = ?
            WHERE eval_status = 'EVALUATING'
            """,
            (now, now),
        )
        await self.db.commit()
        return cursor.rowcount

    async def list_due_eval_job_ids(self, now_iso: str | None = None) -> list[int]:
        """Return CAPTURED and due PENDING_RETRY job IDs ordered oldest-first."""
        cutoff = now_iso or utc_now_iso()
        cursor = await self.db.execute(
            """
            SELECT id
            FROM jobs
            WHERE eval_status IN ('CAPTURED', 'PENDING_RETRY')
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY captured_at ASC, id ASC
            """,
            (cutoff,),
        )
        rows = await cursor.fetchall()
        return [int(row["id"]) for row in rows]

    async def mark_evaluating(self, job_id: int) -> dict[str, Any] | None:
        """Transition a queued job to EVALUATING and return its row if claim succeeded."""
        now = utc_now_iso()
        cursor = await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = 'EVALUATING', updated_at = ?
            WHERE id = ? AND eval_status IN ('CAPTURED', 'PENDING_RETRY')
            """,
            (now, job_id),
        )
        await self.db.commit()
        if cursor.rowcount != 1:
            return None

        row_cur = await self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = await row_cur.fetchone()
        return dict(row) if row is not None else None

    async def save_evaluation_success(
        self,
        *,
        job_id: int,
        was_truncated: bool,
        profile_sha256: str,
        prompt_version: str,
        provider: str,
        model: str,
        tier: str,
        rejection_reason: str | None,
        matched_skills: list[str],
        filtered_out_skills: list[str],
        missing_keywords: list[str],
        bullet_suggestions: list[dict[str, Any]],
        grounding_warning: bool,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        rejection_evidence: str | None = None,
        rejection_unverified: bool = False,
    ) -> None:
        """Persist evaluation telemetry/results and mark job as EVALUATED."""
        now = utc_now_iso()
        await self.db.execute(
            """
            INSERT INTO evaluations (
                job_id, profile_sha256, prompt_version, provider, model,
                tier, rejection_reason, matched_skills_json, filtered_out_skills_json,
                missing_keywords_json, bullet_suggestions_json, grounding_warning,
                input_tokens, output_tokens, latency_ms, evaluated_at,
                rejection_evidence, rejection_unverified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                profile_sha256,
                prompt_version,
                provider,
                model,
                tier,
                rejection_reason,
                json.dumps(matched_skills),
                json.dumps(filtered_out_skills),
                json.dumps(missing_keywords),
                json.dumps(bullet_suggestions),
                1 if grounding_warning else 0,
                input_tokens,
                output_tokens,
                latency_ms,
                now,
                rejection_evidence,
                1 if rejection_unverified else 0,
            ),
        )
        await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = 'EVALUATED',
                was_truncated = ?,
                next_retry_at = NULL,
                last_error = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (1 if was_truncated else 0, now, job_id),
        )
        await self.db.commit()

    async def mark_retry_or_failed(
        self,
        job_id: int,
        error: str,
        max_retries: int = 3,
        base_delay_seconds: int = 30,
    ) -> str:
        """Increment retry_count and set PENDING_RETRY or FAILED_PERMANENT."""
        cur = await self.db.execute("SELECT retry_count FROM jobs WHERE id = ?", (job_id,))
        row = await cur.fetchone()
        if row is None:
            raise ResourceNotFoundError(f"Job {job_id} not found")

        next_count = int(row["retry_count"]) + 1
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        if next_count >= max_retries:
            new_status = "FAILED_PERMANENT"
            next_retry_iso = None
        else:
            new_status = "PENDING_RETRY"
            delay = base_delay_seconds * (4 ** (next_count - 1))
            next_retry_iso = (now_dt + timedelta(seconds=delay)).isoformat()

        await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = ?,
                retry_count = ?,
                next_retry_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (new_status, next_count, next_retry_iso, error[:1000], now_iso, job_id),
        )
        await self.db.commit()
        return new_status

    async def defer_job(self, job_id: int, *, retry_at: datetime, reason: str) -> None:
        """Reschedule a job as PENDING_RETRY at retry_at without incrementing retry_count."""
        now = utc_now_iso()
        cursor = await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = 'PENDING_RETRY',
                next_retry_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (retry_at.astimezone(UTC).isoformat(), reason[:1000], now, job_id),
        )
        await self.db.commit()
        if cursor.rowcount != 1:
            raise ResourceNotFoundError(f"Job {job_id} not found")

    async def reset_job_for_retry(self, job_id: int) -> None:
        """Reset FAILED_PERMANENT or PENDING_RETRY job to CAPTURED for immediate retry."""
        cur = await self.db.execute("SELECT eval_status FROM jobs WHERE id = ?", (job_id,))
        row = await cur.fetchone()
        if row is None:
            raise ResourceNotFoundError(f"Job {job_id} not found")
        if row["eval_status"] not in ("FAILED_PERMANENT", "PENDING_RETRY"):
            raise JobConflictError(
                f"Job {job_id} is in '{row['eval_status']}' and cannot be retried"
            )

        now = utc_now_iso()
        await self.db.execute(
            """
            UPDATE jobs
            SET eval_status = 'CAPTURED',
                retry_count = 0,
                next_retry_at = NULL,
                last_error = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (now, job_id),
        )
        await self.db.commit()

    async def update_triage_status(
        self,
        job_id: int,
        triage_status: str,
        cv_sha256: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Update orthogonal triage_status and bind CV snapshot when APPLIED."""
        cur = await self.db.execute("SELECT id FROM jobs WHERE id = ?", (job_id,))
        if await cur.fetchone() is None:
            raise ResourceNotFoundError(f"Job {job_id} not found")

        now = utc_now_iso()
        if triage_status == "APPLIED":
            if not cv_sha256:
                raise JobConflictError("cv_sha256 is required when marking a job as APPLIED")
            cv_cur = await self.db.execute(
                "SELECT sha256 FROM cv_blobs WHERE sha256 = ?", (cv_sha256,)
            )
            if await cv_cur.fetchone() is None:
                raise ResourceNotFoundError(f"CV blob '{cv_sha256}' not found")

            await self.db.execute(
                """
                INSERT INTO job_applications (job_id, cv_sha256, applied_at, notes)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    cv_sha256 = excluded.cv_sha256,
                    applied_at = excluded.applied_at,
                    notes = excluded.notes
                """,
                (job_id, cv_sha256, now, notes),
            )

        await self.db.execute(
            "UPDATE jobs SET triage_status = ?, updated_at = ? WHERE id = ?",
            (triage_status, now, job_id),
        )
        await self.db.commit()
        detail = await self.get_job_detail(job_id)
        assert detail is not None
        return detail

    async def add_application_event(
        self,
        job_id: int,
        *,
        stage: str,
        occurred_on: str,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Append an outcome event to a submitted application."""
        app_cur = await self.db.execute(
            "SELECT job_id FROM job_applications WHERE job_id = ?", (job_id,)
        )
        if await app_cur.fetchone() is None:
            raise JobConflictError(f"Job {job_id} has no submitted application; mark it APPLIED")

        cursor = await self.db.execute(
            """
            INSERT INTO application_events (job_id, stage, occurred_on, notes, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_id, stage, occurred_on, notes, utc_now_iso()),
        )
        await self.db.commit()
        row_cur = await self.db.execute(
            "SELECT * FROM application_events WHERE id = ?", (cursor.lastrowid,)
        )
        row = await row_cur.fetchone()
        assert row is not None
        return dict(row)

    async def delete_application_event(self, job_id: int, event_id: int) -> None:
        """Delete one outcome event (to correct a mistake)."""
        cursor = await self.db.execute(
            "DELETE FROM application_events WHERE id = ? AND job_id = ?", (event_id, job_id)
        )
        await self.db.commit()
        if cursor.rowcount != 1:
            raise ResourceNotFoundError(f"Event {event_id} not found for job {job_id}")

    async def list_application_events(self, job_id: int) -> list[dict[str, Any]]:
        """List a job's outcome events oldest first."""
        cur = await self.db.execute(
            """
            SELECT * FROM application_events
            WHERE job_id = ?
            ORDER BY occurred_on ASC, id ASC
            """,
            (job_id,),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def list_application_outcome_rows(self) -> list[dict[str, Any]]:
        """One row per submitted application with its latest tier, CV and events."""
        cur = await self.db.execute(
            """
            SELECT
                ja.job_id, ja.applied_at, ja.cv_sha256,
                cb.original_filename AS cv_filename,
                j.title, j.company, j.source,
                (
                    SELECT e.tier FROM evaluations e
                    WHERE e.job_id = j.id
                    ORDER BY e.id DESC
                    LIMIT 1
                ) AS tier
            FROM job_applications ja
            JOIN jobs j ON j.id = ja.job_id
            LEFT JOIN cv_blobs cb ON cb.sha256 = ja.cv_sha256
            ORDER BY ja.applied_at ASC, ja.job_id ASC
            """
        )
        rows = [dict(row) for row in await cur.fetchall()]
        events_cur = await self.db.execute(
            "SELECT * FROM application_events ORDER BY occurred_on ASC, id ASC"
        )
        events_by_job: dict[int, list[dict[str, Any]]] = {}
        for event in await events_cur.fetchall():
            events_by_job.setdefault(int(event["job_id"]), []).append(dict(event))
        for row in rows:
            row["events"] = events_by_job.get(int(row["job_id"]), [])
        return rows

    async def list_latest_evaluations_for_gaps(
        self, captured_since: str | None = None
    ) -> list[dict[str, Any]]:
        """One row per evaluated job (latest evaluation) for skill-gap aggregation."""
        params: list[Any] = []
        since_clause = ""
        if captured_since:
            since_clause = "AND j.captured_at >= ?"
            params.append(captured_since)
        cur = await self.db.execute(
            f"""
            SELECT j.id AS job_id, j.title, j.cleaned_jd_text, j.triage_status,
                   e.tier, e.missing_keywords_json
            FROM jobs j
            JOIN evaluations e ON e.id = (
                SELECT e2.id FROM evaluations e2
                WHERE e2.job_id = j.id
                ORDER BY e2.id DESC
                LIMIT 1
            )
            WHERE j.eval_status = 'EVALUATED' {since_clause}
            ORDER BY j.captured_at DESC, j.id DESC
            """,
            params,
        )
        rows = []
        for row in await cur.fetchall():
            item = dict(row)
            item["missing_keywords"] = json.loads(item.pop("missing_keywords_json") or "[]")
            rows.append(item)
        return rows

    async def upsert_human_label(
        self, job_id: int, *, tier: str, blind: bool, notes: str | None = None
    ) -> dict[str, Any]:
        """Save your own tier judgment for an evaluated job (replaces any earlier label)."""
        cur = await self.db.execute("SELECT eval_status FROM jobs WHERE id = ?", (job_id,))
        row = await cur.fetchone()
        if row is None:
            raise ResourceNotFoundError(f"Job {job_id} not found")
        if row["eval_status"] != "EVALUATED":
            raise JobConflictError(f"Job {job_id} has no evaluation to compare against yet")
        await self.db.execute(
            """
            INSERT INTO human_labels (job_id, tier, blind, notes, labeled_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                tier = excluded.tier,
                blind = excluded.blind,
                notes = excluded.notes,
                labeled_at = excluded.labeled_at
            """,
            (job_id, tier, 1 if blind else 0, notes, utc_now_iso()),
        )
        await self.db.commit()
        label = await self.get_human_label(job_id)
        assert label is not None
        return label

    async def get_human_label(self, job_id: int) -> dict[str, Any] | None:
        """Fetch your label for one job."""
        cur = await self.db.execute("SELECT * FROM human_labels WHERE job_id = ?", (job_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        label = dict(row)
        label["blind"] = bool(label["blind"])
        return label

    async def delete_human_label(self, job_id: int) -> None:
        """Remove your label for one job."""
        cursor = await self.db.execute("DELETE FROM human_labels WHERE job_id = ?", (job_id,))
        await self.db.commit()
        if cursor.rowcount != 1:
            raise ResourceNotFoundError(f"No label for job {job_id}")

    async def next_unlabeled_job(self, after_id: int = 0) -> tuple[dict[str, Any] | None, int]:
        """Next evaluated, unlabeled job after after_id (wrapping), plus how many remain."""
        base = """
            FROM jobs j
            WHERE j.eval_status = 'EVALUATED'
              AND NOT EXISTS (SELECT 1 FROM human_labels h WHERE h.job_id = j.id)
        """
        count_cur = await self.db.execute(f"SELECT COUNT(*) AS cnt {base}")
        remaining = int((await count_cur.fetchone())["cnt"])
        for clause, params in (("AND j.id > ?", (after_id,)), ("", ())):
            cur = await self.db.execute(
                f"""
                SELECT j.id, j.title, j.company, j.source, j.canonical_url,
                       j.cleaned_jd_text, j.was_truncated
                {base} {clause}
                ORDER BY j.id ASC
                LIMIT 1
                """,
                params,
            )
            row = await cur.fetchone()
            if row is not None:
                return dict(row), remaining
        return None, remaining

    async def list_label_comparison_rows(self) -> list[dict[str, Any]]:
        """Your labels joined with each job's latest evaluation."""
        cur = await self.db.execute(
            """
            SELECT h.job_id, h.tier AS human_tier, h.blind, h.notes, h.labeled_at,
                   j.title, j.company,
                   e.tier AS ai_tier, e.rejection_unverified, e.rejection_reason,
                   e.prompt_version, e.model
            FROM human_labels h
            JOIN jobs j ON j.id = h.job_id
            JOIN evaluations e ON e.id = (
                SELECT e2.id FROM evaluations e2
                WHERE e2.job_id = h.job_id
                ORDER BY e2.id DESC
                LIMIT 1
            )
            ORDER BY h.labeled_at ASC, h.job_id ASC
            """
        )
        rows = []
        for row in await cur.fetchall():
            item = dict(row)
            item["blind"] = bool(item["blind"])
            item["rejection_unverified"] = bool(item["rejection_unverified"])
            rows.append(item)
        return rows

    async def upgrade_alert_job_text(
        self,
        job_id: int,
        *,
        cleaned_jd_text: str,
        jd_sha256: str,
        extraction_method: str,
        company: str | None,
        title: str | None,
    ) -> None:
        """Replace an email-alert snippet with the full posting and queue re-evaluation."""
        now = utc_now_iso()
        await self.db.execute(
            """
            UPDATE jobs
            SET cleaned_jd_text = ?,
                jd_sha256 = ?,
                extraction_method = ?,
                company = COALESCE(?, company),
                title = COALESCE(?, title),
                eval_status = CASE WHEN eval_status = 'EVALUATING' THEN eval_status
                                   ELSE 'CAPTURED' END,
                retry_count = 0,
                next_retry_at = NULL,
                last_error = NULL,
                updated_at = ?
            WHERE id = ? AND extraction_method = 'email_alert'
            """,
            (cleaned_jd_text, jd_sha256, extraction_method, company, title, now, job_id),
        )
        await self.db.commit()

    async def processed_alert_message_ids(self, message_ids: list[str]) -> set[str]:
        """Which of these email Message-IDs were already ingested."""
        if not message_ids:
            return set()
        placeholders = ",".join("?" for _ in message_ids)
        cur = await self.db.execute(
            f"SELECT message_id FROM email_alert_messages WHERE message_id IN ({placeholders})",
            message_ids,
        )
        return {row["message_id"] for row in await cur.fetchall()}

    async def record_alert_message(
        self,
        *,
        message_id: str,
        sender: str,
        subject: str | None,
        received_at: str | None,
        jobs_found: int,
        jobs_new: int,
        unresolved_links: int,
        via: str,
    ) -> None:
        """Remember an ingested alert email."""
        await self.db.execute(
            """
            INSERT OR IGNORE INTO email_alert_messages (
                message_id, sender, subject, received_at, jobs_found, jobs_new,
                unresolved_links, via, processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                sender,
                subject,
                received_at,
                jobs_found,
                jobs_new,
                unresolved_links,
                via,
                utc_now_iso(),
            ),
        )
        await self.db.commit()

    async def list_alert_messages(self, limit: int = 30) -> list[dict[str, Any]]:
        """Most recently ingested alert emails."""
        cur = await self.db.execute(
            "SELECT * FROM email_alert_messages ORDER BY processed_at DESC LIMIT ?", (limit,)
        )
        return [dict(row) for row in await cur.fetchall()]

    async def list_answers(self) -> list[dict[str, Any]]:
        """Return the answer bank ordered for display."""
        cur = await self.db.execute(
            "SELECT key, label, answer, sort_order, updated_at FROM answer_bank "
            "ORDER BY sort_order, label"
        )
        return [dict(row) for row in await cur.fetchall()]

    async def upsert_answer(self, key: str, label: str, answer: str, sort_order: int) -> None:
        """Insert or replace one reusable screening-question answer."""
        await self.db.execute(
            """
            INSERT INTO answer_bank (key, label, answer, sort_order, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                label = excluded.label,
                answer = excluded.answer,
                sort_order = excluded.sort_order,
                updated_at = excluded.updated_at
            """,
            (key, label, answer, sort_order, utc_now_iso()),
        )
        await self.db.commit()

    async def delete_answer(self, key: str) -> None:
        """Remove one answer bank entry; missing keys are ignored."""
        await self.db.execute("DELETE FROM answer_bank WHERE key = ?", (key,))
        await self.db.commit()

    async def save_application_pack(self, job_id: int, pack: dict[str, Any]) -> int:
        """Store a newly generated application pack and return its id."""
        now = utc_now_iso()
        cur = await self.db.execute(
            """
            INSERT INTO application_packs (
                job_id, profile_sha256, prompt_version, model, cv_suggestions_json,
                dropped_suggestions_json, cover_letter, warnings_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                pack["profile_sha256"],
                pack["prompt_version"],
                pack["model"],
                json.dumps(pack["cv_suggestions"], ensure_ascii=False),
                json.dumps(pack["dropped_suggestions"], ensure_ascii=False),
                pack["cover_letter"],
                json.dumps(pack["warnings"], ensure_ascii=False),
                now,
                now,
            ),
        )
        await self.db.commit()
        return int(cur.lastrowid or 0)

    async def get_latest_pack(self, job_id: int) -> dict[str, Any] | None:
        """Return the newest application pack for a job, decoded, or None."""
        cur = await self.db.execute(
            "SELECT * FROM application_packs WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        pack = dict(row)
        pack["cv_suggestions"] = json.loads(pack.pop("cv_suggestions_json"))
        pack["dropped_suggestions"] = json.loads(pack.pop("dropped_suggestions_json"))
        pack["warnings"] = json.loads(pack.pop("warnings_json"))
        pack["cover_letter_final"] = pack["cover_letter_edited"] or pack["cover_letter"]
        return pack

    async def update_pack_cover_letter(self, job_id: int, text: str | None) -> None:
        """Save the user's edited cover letter on the latest pack (None restores the draft)."""
        pack = await self.get_latest_pack(job_id)
        if pack is None:
            raise ResourceNotFoundError(f"No application pack for job {job_id}")
        await self.db.execute(
            "UPDATE application_packs SET cover_letter_edited = ?, updated_at = ? WHERE id = ?",
            (text, utc_now_iso(), pack["id"]),
        )
        await self.db.commit()

    async def list_recent_packs(self, limit: int = 20) -> list[dict[str, Any]]:
        """Jobs with a pack, newest pack first, for the extension's job picker."""
        cur = await self.db.execute(
            """
            SELECT j.id AS job_id, j.title, j.company, j.triage_status,
                   MAX(p.created_at) AS pack_created_at
            FROM application_packs p
            JOIN jobs j ON j.id = p.job_id
            GROUP BY j.id
            ORDER BY pack_created_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def count_daily_packs(self, utc_day_prefix: str | None = None) -> int:
        """Count application packs generated today (UTC) for the pack quota."""
        day = utc_day_prefix or datetime.now(UTC).strftime("%Y-%m-%d")
        cur = await self.db.execute(
            "SELECT COUNT(*) AS cnt FROM application_packs WHERE created_at LIKE ?",
            (f"{day}%",),
        )
        row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def upsert_cv_blob(
        self,
        *,
        sha256: str,
        original_filename: str,
        size_bytes: int,
        storage_path: str,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a CV blob record or return existing metadata if hash already stored."""
        cur = await self.db.execute("SELECT * FROM cv_blobs WHERE sha256 = ?", (sha256,))
        existing = await cur.fetchone()
        if existing is not None:
            return dict(existing), False

        now = utc_now_iso()
        await self.db.execute(
            """
            INSERT INTO cv_blobs (sha256, original_filename, size_bytes, storage_path, uploaded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sha256, original_filename, size_bytes, storage_path, now),
        )
        await self.db.commit()
        cur = await self.db.execute("SELECT * FROM cv_blobs WHERE sha256 = ?", (sha256,))
        row = await cur.fetchone()
        assert row is not None
        return dict(row), True

    async def get_cv_blob(self, sha256: str) -> dict[str, Any] | None:
        """Fetch CV blob metadata by SHA-256."""
        cur = await self.db.execute("SELECT * FROM cv_blobs WHERE sha256 = ?", (sha256,))
        row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_cv_blobs(self) -> list[dict[str, Any]]:
        """List all uploaded CV blobs ordered newest-first."""
        cur = await self.db.execute("SELECT * FROM cv_blobs ORDER BY uploaded_at DESC")
        return [dict(row) for row in await cur.fetchall()]

    async def list_jobs(
        self,
        *,
        triage_status: str | None = None,
        eval_status: str | None = None,
        tier: str | None = None,
        extraction_method: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List jobs with their latest evaluation summary and total matching count."""
        conditions: list[str] = []
        params: list[Any] = []

        if triage_status:
            conditions.append("j.triage_status = ?")
            params.append(triage_status)
        if eval_status:
            conditions.append("j.eval_status = ?")
            params.append(eval_status)
        if tier:
            conditions.append("e.tier = ?")
            params.append(tier)
        if extraction_method:
            conditions.append("j.extraction_method = ?")
            params.append(extraction_method)
        if q:
            conditions.append("(j.title LIKE ? OR j.company LIKE ? OR j.cleaned_jd_text LIKE ?)")
            pattern = f"%{q}%"
            params.extend([pattern, pattern, pattern])

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        base_from = f"""
            FROM jobs j
            LEFT JOIN evaluations e ON e.id = (
                SELECT e2.id FROM evaluations e2
                WHERE e2.job_id = j.id
                ORDER BY e2.id DESC
                LIMIT 1
            )
            LEFT JOIN job_applications ja ON ja.job_id = j.id
            {where_clause}
        """

        count_cur = await self.db.execute(f"SELECT COUNT(*) AS cnt {base_from}", params)
        total = int((await count_cur.fetchone())["cnt"])

        rows_cur = await self.db.execute(
            f"""
            SELECT
                j.*,
                e.tier AS eval_tier,
                e.rejection_reason AS eval_rejection_reason,
                e.rejection_evidence AS eval_rejection_evidence,
                e.rejection_unverified AS eval_rejection_unverified,
                e.grounding_warning AS eval_grounding_warning,
                e.profile_sha256 AS eval_profile_sha256,
                e.latency_ms AS eval_latency_ms,
                e.matched_skills_json AS eval_matched_skills_json,
                e.missing_keywords_json AS eval_missing_keywords_json,
                ja.cv_sha256 AS applied_cv_sha256,
                ja.applied_at AS applied_at,
                (
                    SELECT ae.stage FROM application_events ae
                    WHERE ae.job_id = j.id
                    ORDER BY ae.occurred_on DESC, ae.id DESC
                    LIMIT 1
                ) AS application_stage
            {base_from}
            ORDER BY j.captured_at DESC, j.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        items = [self._hydrate_summary_row(dict(row)) for row in await rows_cur.fetchall()]
        return items, total

    async def get_job_detail(
        self, job_id: int, current_profile_sha256: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch full job details, latest evaluation, staleness flag, and application."""
        job_cur = await self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        job_row = await job_cur.fetchone()
        if job_row is None:
            return None

        job = dict(job_row)
        job["was_truncated"] = bool(job["was_truncated"])
        job["is_possible_duplicate"] = bool(job["is_possible_duplicate"])

        eval_cur = await self.db.execute(
            "SELECT * FROM evaluations WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        )
        eval_row = await eval_cur.fetchone()
        evaluation: dict[str, Any] | None = None
        is_stale_profile = False
        if eval_row is not None:
            raw_eval = dict(eval_row)
            evaluation = {
                "id": raw_eval["id"],
                "profile_sha256": raw_eval["profile_sha256"],
                "prompt_version": raw_eval["prompt_version"],
                "provider": raw_eval["provider"],
                "model": raw_eval["model"],
                "tier": raw_eval["tier"],
                "rejection_reason": raw_eval["rejection_reason"],
                "rejection_evidence": raw_eval["rejection_evidence"],
                "rejection_unverified": bool(raw_eval["rejection_unverified"]),
                "matched_skills": json.loads(raw_eval["matched_skills_json"]),
                "filtered_out_skills": json.loads(raw_eval["filtered_out_skills_json"]),
                "missing_keywords": json.loads(raw_eval["missing_keywords_json"]),
                "bullet_suggestions": json.loads(raw_eval["bullet_suggestions_json"]),
                "grounding_warning": bool(raw_eval["grounding_warning"]),
                "input_tokens": raw_eval["input_tokens"],
                "output_tokens": raw_eval["output_tokens"],
                "latency_ms": raw_eval["latency_ms"],
                "evaluated_at": raw_eval["evaluated_at"],
            }
            if current_profile_sha256 is not None:
                is_stale_profile = raw_eval["profile_sha256"] != current_profile_sha256

        app_cur = await self.db.execute(
            """
            SELECT ja.job_id, ja.cv_sha256, ja.applied_at, ja.notes, cb.original_filename
            FROM job_applications ja
            JOIN cv_blobs cb ON cb.sha256 = ja.cv_sha256
            WHERE ja.job_id = ?
            """,
            (job_id,),
        )
        app_row = await app_cur.fetchone()
        application: dict[str, Any] | None = None
        if app_row is not None:
            application = dict(app_row)
            application["events"] = await self.list_application_events(job_id)
            application["current_stage"] = (
                application["events"][-1]["stage"] if application["events"] else "APPLIED"
            )

        return {
            **job,
            "human_label": await self.get_human_label(job_id),
            "evaluation": evaluation,
            "is_stale_profile": is_stale_profile,
            "application": application,
        }

    async def count_daily_evaluations(self, utc_day_prefix: str | None = None) -> int:
        """Count evaluations recorded today (UTC) for daily quota circuit breaker."""
        day = utc_day_prefix or datetime.now(UTC).strftime("%Y-%m-%d")
        cur = await self.db.execute(
            "SELECT COUNT(*) AS cnt FROM evaluations WHERE evaluated_at LIKE ?",
            (f"{day}%",),
        )
        row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def health_check(self) -> int:
        """Run a lightweight read query verifying SQLite responsiveness."""
        cur = await self.db.execute("SELECT COUNT(*) AS cnt FROM jobs")
        row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    @staticmethod
    def _hydrate_summary_row(row: dict[str, Any]) -> dict[str, Any]:
        row["was_truncated"] = bool(row["was_truncated"])
        row["is_possible_duplicate"] = bool(row["is_possible_duplicate"])
        row["eval_grounding_warning"] = bool(row.get("eval_grounding_warning") or 0)
        row["eval_rejection_unverified"] = bool(row.get("eval_rejection_unverified") or 0)
        if row.get("applied_at") and not row.get("application_stage"):
            row["application_stage"] = "APPLIED"
        row["eval_matched_skills"] = (
            json.loads(row.pop("eval_matched_skills_json"))
            if row.get("eval_matched_skills_json")
            else []
        )
        row["eval_missing_keywords"] = (
            json.loads(row.pop("eval_missing_keywords_json"))
            if row.get("eval_missing_keywords_json")
            else []
        )
        return row
