"""In-process durable asyncio.Queue worker and startup crash-recovery loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app.db.repositories import JobRepository

logger = logging.getLogger("job_triage.worker")

EvalHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class RetryableEvalError(Exception):
    """Transient evaluation failure eligible for exponential backoff retry."""


class DeferredEvalError(Exception):
    """Evaluation cannot run until a known time; reschedule without consuming a retry."""

    def __init__(self, message: str, *, retry_at: datetime) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class EvalWorker:
    """Single-process background worker backed by SQLite state."""

    def __init__(
        self,
        repo: JobRepository,
        eval_handler: EvalHandler | None = None,
        *,
        max_queue_size: int = 1000,
        max_retries: int = 3,
        sweeper_interval_seconds: float = 30.0,
    ) -> None:
        self.repo = repo
        self.eval_handler = eval_handler
        self.queue: asyncio.Queue[int] = asyncio.Queue(maxsize=max_queue_size)
        self.max_retries = max_retries
        self.sweeper_interval_seconds = sweeper_interval_seconds
        self._enqueued_ids: set[int] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()

    async def recover_and_enqueue_on_startup(self) -> tuple[int, int]:
        """Reset all interrupted EVALUATING rows and re-enqueue due SQLite jobs."""
        reset_count = await self.repo.reset_evaluating_on_boot()
        due_ids = await self.repo.list_due_eval_job_ids()
        enqueued = 0
        for job_id in due_ids:
            if self.enqueue(job_id):
                enqueued += 1
        logger.info(
            "Startup crash recovery complete: reset_evaluating=%d enqueued=%d",
            reset_count,
            enqueued,
        )
        return reset_count, enqueued

    def enqueue(self, job_id: int) -> bool:
        """Push a job ID onto the in-memory queue if not already queued."""
        if job_id in self._enqueued_ids:
            return False
        try:
            self.queue.put_nowait(job_id)
            self._enqueued_ids.add(job_id)
            return True
        except asyncio.QueueFull:
            logger.warning("In-memory queue full; job_id=%d remains durable in SQLite", job_id)
            return False

    def start(self) -> None:
        """Spawn the background consumer and periodic retry sweeper."""
        self._stop_event.clear()
        self._tasks = [
            asyncio.create_task(self._consumer_loop(), name="eval-consumer"),
            asyncio.create_task(self._sweeper_loop(), name="eval-sweeper"),
        ]

    async def stop(self) -> None:
        """Stop background loops gracefully."""
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _consumer_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job_id = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except TimeoutError:
                continue

            try:
                await self._process_job(job_id)
            except Exception as exc:  # noqa: BLE001 - worker loop must never crash
                logger.exception("Unexpected error processing job_id=%d: %s", job_id, exc)
            finally:
                self._enqueued_ids.discard(job_id)
                self.queue.task_done()

    async def _sweeper_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.sweeper_interval_seconds
                )
            except TimeoutError:
                try:
                    due_ids = await self.repo.list_due_eval_job_ids()
                    for job_id in due_ids:
                        self.enqueue(job_id)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Retry sweeper error: %s", exc)

    async def _process_job(self, job_id: int) -> None:
        if self.eval_handler is None:
            return

        job = await self.repo.mark_evaluating(job_id)
        if job is None:
            return

        try:
            result = await self.eval_handler(job)
            await self.repo.save_evaluation_success(job_id=job_id, **result)
        except DeferredEvalError as exc:
            await self.repo.defer_job(job_id, retry_at=exc.retry_at, reason=str(exc))
            logger.info(
                "Evaluation deferred for job_id=%d until %s: %s",
                job_id,
                exc.retry_at.isoformat(),
                exc,
            )
        except Exception as exc:  # noqa: BLE001
            new_status = await self.repo.mark_retry_or_failed(
                job_id,
                error=str(exc),
                max_retries=self.max_retries,
            )
            logger.warning(
                "Evaluation failed for job_id=%d -> %s: %s",
                job_id,
                new_status,
                exc,
            )
