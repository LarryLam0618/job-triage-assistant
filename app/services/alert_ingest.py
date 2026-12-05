"""Fetch job-alert emails over IMAP (read-only) or from uploads, and capture their jobs."""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.config import Settings
from app.db.repositories import JobRepository
from app.services.capture import EMAIL_ALERT_METHOD, CaptureTextTooShortError, capture_job
from app.services.email_alerts import parse_alert_email
from app.services.worker import EvalWorker

logger = logging.getLogger("job_triage.alerts")

MAX_MESSAGES_PER_RUN = 200
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_FILES = 50


@dataclass(slots=True)
class IngestSummary:
    """What one ingest run did."""

    emails_read: int = 0
    emails_new: int = 0
    emails_already_seen: int = 0
    emails_wrong_sender: int = 0
    jobs_found: int = 0
    jobs_new: int = 0
    jobs_duplicate: int = 0
    unresolved_links: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def ingest_raw_emails(
    repo: JobRepository,
    worker: EvalWorker,
    raws: list[bytes],
    *,
    via: str,
    allowed_domains: tuple[str, ...] | None,
) -> IngestSummary:
    """Parse emails and capture their jobs; each Message-ID is processed once.

    allowed_domains=None accepts any sender (manual uploads, including forwarded alerts);
    links are still only taken from JobsDB, LinkedIn and Indeed.
    """
    summary = IngestSummary(emails_read=len(raws))
    for raw in raws:
        try:
            parsed = parse_alert_email(raw)
        except Exception as exc:  # noqa: BLE001 - one bad email must not stop the run
            summary.errors.append(f"Could not parse an email: {exc}")
            continue
        if await repo.processed_alert_message_ids([parsed.message_id]):
            summary.emails_already_seen += 1
            continue
        if allowed_domains is not None and not any(
            parsed.sender == d or parsed.sender.endswith(f".{d}") for d in allowed_domains
        ):
            summary.emails_wrong_sender += 1
            continue

        jobs_new = 0
        for job in parsed.jobs:
            try:
                outcome = await capture_job(
                    repo,
                    worker,
                    raw_url=job.url,
                    text=job.capture_text(),
                    extraction_method=EMAIL_ALERT_METHOD,
                    source_hint=job.source,
                    platform_job_id=job.platform_job_id,
                    company=job.company,
                    title=job.title,
                )
            except CaptureTextTooShortError:
                continue
            if outcome.duplicate_status == "exact_duplicate":
                summary.jobs_duplicate += 1
            else:
                jobs_new += 1
        summary.emails_new += 1
        summary.jobs_found += len(parsed.jobs)
        summary.jobs_new += jobs_new
        summary.unresolved_links += parsed.unresolved_links
        await repo.record_alert_message(
            message_id=parsed.message_id,
            sender=parsed.sender,
            subject=parsed.subject,
            received_at=parsed.received_at,
            jobs_found=len(parsed.jobs),
            jobs_new=jobs_new,
            unresolved_links=parsed.unresolved_links,
            via=via,
        )
    return summary


class UploadRejectedError(ValueError):
    """Raised when uploaded .eml files exceed the count or size limits."""


async def read_eml_uploads(files: list[Any]) -> list[bytes]:
    """Read uploaded .eml files (FastAPI UploadFile) within the size and count limits."""
    if len(files) > MAX_UPLOAD_FILES:
        raise UploadRejectedError(f"Upload at most {MAX_UPLOAD_FILES} files at a time")
    raws: list[bytes] = []
    for upload in files:
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise UploadRejectedError(f"{upload.filename} is larger than 2 MB")
        if data:
            raws.append(data)
    return raws


def mask_email(address: str) -> str:
    """Show enough of the mailbox address to recognise it."""
    local, _, domain = address.partition("@")
    if not domain:
        return address[:2] + "***"
    return f"{local[:2]}***@{domain}"


def _quote_mailbox(name: str) -> str:
    if name.startswith('"') or (" " not in name and "/" not in name):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fetch_alert_emails(
    settings: Settings,
    *,
    since: date,
    imap_factory: Callable[[str, int], Any] = imaplib.IMAP4_SSL,
    max_messages: int = MAX_MESSAGES_PER_RUN,
) -> list[bytes]:
    """Read matching emails without changing them (read-only folder, BODY.PEEK)."""
    conn = imap_factory(settings.imap_host, settings.imap_port)
    try:
        conn.login(settings.imap_user, settings.imap_password.get_secret_value())
        typ, _ = conn.select(_quote_mailbox(settings.imap_folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Cannot open mail folder {settings.imap_folder!r}")
        since_str = since.strftime("%d-%b-%Y")
        uids: set[bytes] = set()
        for domain in settings.sender_domains:
            typ, data = conn.uid("SEARCH", None, "SINCE", since_str, "FROM", f'"{domain}"')
            if typ == "OK" and data and data[0]:
                uids.update(data[0].split())
        raws: list[bytes] = []
        for uid in sorted(uids, key=int)[-max_messages:]:
            typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK":
                continue
            for part in data:
                if isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], bytes):
                    raws.append(part[1])
                    break
        return raws
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


class AlertPoller:
    """Checks the mailbox on a timer and on demand; keeps the last run's status."""

    def __init__(
        self,
        repo: JobRepository,
        worker: EvalWorker,
        settings: Settings,
        *,
        imap_factory: Callable[[str, int], Any] = imaplib.IMAP4_SSL,
    ) -> None:
        self.repo = repo
        self.worker = worker
        self.settings = settings
        self.imap_factory = imap_factory
        self.last_run_at: str | None = None
        self.last_summary: IngestSummary | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def configured(self) -> bool:
        return self.settings.email_configured

    async def run_once(self) -> IngestSummary:
        """Fetch and ingest now (one run at a time)."""
        if not self.configured:
            raise RuntimeError("Email alerts are not configured (set IMAP_USER and IMAP_PASSWORD)")
        async with self._lock:
            since = datetime.now(UTC).date() - timedelta(days=self.settings.email_lookback_days)
            try:
                raws = await asyncio.to_thread(
                    fetch_alert_emails, self.settings, since=since, imap_factory=self.imap_factory
                )
                summary = await ingest_raw_emails(
                    self.repo,
                    self.worker,
                    raws,
                    via="imap",
                    allowed_domains=self.settings.sender_domains,
                )
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.last_run_at = datetime.now(UTC).isoformat()
                raise
            self.last_error = None
            self.last_summary = summary
            self.last_run_at = datetime.now(UTC).isoformat()
            return summary

    def start(self) -> None:
        """Poll every EMAIL_POLL_MINUTES when configured (0 turns the timer off)."""
        if self.configured and self.settings.email_poll_minutes > 0:
            self._task = asyncio.create_task(self._loop(), name="email-alert-poller")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(10)
        while True:
            try:
                summary = await self.run_once()
                logger.info("Email alerts: %s", summary.as_dict())
            except Exception as exc:  # noqa: BLE001 - keep polling after errors
                logger.warning("Email alert check failed: %s", exc)
            await asyncio.sleep(self.settings.email_poll_minutes * 60)
