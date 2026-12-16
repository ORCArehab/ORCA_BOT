"""Job primitives: immutable job snapshot, handler context, enqueue-then-dispatch helper,
and the retry/backoff policy (ARCHITECTURE §6)."""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.config import Settings
from app.core.exceptions import ConcurrencyConflict, OrcaError
from app.domain.enums import JobType
from app.domain.ports import Clock, TaskDispatcher, UnitOfWork
from app.workers.dispatchers import safe_dispatch

if TYPE_CHECKING:
    from app.container import Container
    from app.database.models import ProcessingJob

logger = logging.getLogger(__name__)

MAX_KEY_LENGTH = 512


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    """Detached copy of a claimed job row (safe to use after the session closed)."""

    id: UUID
    job_type: JobType
    idempotency_key: str
    meeting_instance_id: UUID | None
    payload: dict[str, Any]
    attempts: int
    max_attempts: int

    @classmethod
    def from_row(cls, row: ProcessingJob) -> JobSnapshot:
        return cls(
            id=row.id,
            job_type=JobType(row.job_type),
            idempotency_key=row.idempotency_key,
            meeting_instance_id=row.meeting_instance_id,
            payload=dict(row.payload or {}),
            attempts=int(row.attempts or 0),
            max_attempts=int(row.max_attempts or 1),
        )


@dataclass(slots=True)
class Enqueuer:
    """Enqueue durable jobs inside a UoW; dispatch them only after the caller committed."""

    clock: Clock
    pending: list[tuple[UUID, float]] = field(default_factory=list)

    async def enqueue(self, uow: UnitOfWork, job_type: JobType, key: str, *,
                      meeting_instance_id: UUID | None = None,
                      payload: dict[str, Any] | None = None,
                      run_after: datetime | None = None,
                      max_attempts: int | None = None) -> tuple[ProcessingJob, bool]:
        if len(key) > MAX_KEY_LENGTH:
            raise ValueError("idempotency key too long")
        job, created = await uow.jobs.enqueue(
            job_type, key, meeting_instance_id=meeting_instance_id, payload=payload,
            run_after=run_after, max_attempts=max_attempts,
        )
        if created:
            delay = 0.0
            if run_after is not None:
                delay = max(0.0, (run_after - self.clock.now()).total_seconds())
            self.pending.append((job.id, delay))
        return job, created

    def discard(self) -> None:
        self.pending.clear()

    async def flush(self, dispatcher: TaskDispatcher) -> int:
        """Dispatch everything recorded so far. Dispatching an id whose transaction was
        rolled back is harmless (claim finds nothing)."""
        items, self.pending = self.pending, []
        for job_id, delay in items:
            await safe_dispatch(dispatcher, job_id, delay_seconds=delay)
        return len(items)


@dataclass(slots=True)
class JobContext:
    job: JobSnapshot
    container: Container
    enqueuer: Enqueuer

    @property
    def now(self) -> datetime:
        return self.container.clock.now()


JobHandlerFn = Callable[[JobContext], Awaitable[None]]
FailureHookFn = Callable[[JobContext, OrcaError], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class JobHandler:
    handle: JobHandlerFn
    # Called once when the job fails permanently (e.g. move the meeting to FAILED).
    on_permanent_failure: FailureHookFn | None = None


# ---------------------------------------------------------------------------------------------
# Retry policy
# ---------------------------------------------------------------------------------------------

CONFLICT_RETRY_CAP_SECONDS = 5.0


def is_retryable(error: BaseException) -> bool:
    if isinstance(error, OrcaError):
        return bool(error.retryable)
    # Unknown (non-domain) exceptions are treated as transient, bounded by max_attempts.
    return True


def backoff_seconds(attempt: int, settings: Settings, rng: random.Random | None = None,
                    *, retry_after: float | None = None, conflict: bool = False) -> float:
    """``min(base * 2^(attempt-1), max)`` + up to 20% jitter; honours ``retry_after``."""
    attempt = max(1, attempt)
    base = float(settings.job_backoff_base_seconds)
    cap = float(settings.job_backoff_max_seconds)
    delay = min(base * (2 ** (attempt - 1)), cap)
    if conflict:
        delay = min(delay, CONFLICT_RETRY_CAP_SECONDS)
    jitter = (rng or random.Random()).uniform(0, delay * 0.2)  # noqa: S311 - not crypto
    delay += jitter
    if retry_after is not None and retry_after > 0:
        delay = max(delay, float(retry_after))
    return delay


def next_retry_at(error: OrcaError, *, attempts: int, max_attempts: int, now: datetime,
                  settings: Settings, rng: random.Random | None = None) -> datetime | None:
    """None => permanent failure."""
    if not is_retryable(error) or attempts >= max_attempts:
        return None
    delay = backoff_seconds(
        attempts, settings, rng, retry_after=error.retry_after_seconds,
        conflict=isinstance(error, ConcurrencyConflict),
    )
    return now + timedelta(seconds=delay)
