"""Durable job runner: claim (lease) → handler → complete | fail with retry/backoff.

Safety properties:
* Claim is atomic in the DB (JobRepository.claim); a duplicate Cloud Task for the same job is
  a no-op (``NOT_CLAIMED``). A crashed worker's lease expires and reconcile re-dispatches.
* Handlers are idempotent; jobs they enqueue are dispatched only after their transaction.
* Error text persisted on the job row is the stable ``code: message`` of ``OrcaError``s
  (which by contract carry no sensitive payloads) or just the exception *type* otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import uuid
from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import ConcurrencyConflict, OrcaError
from app.core.request_context import bind_context
from app.domain.enums import JobType
from app.workers.dispatchers import safe_dispatch
from app.workers.jobs import Enqueuer, JobContext, JobHandler, JobSnapshot, next_retry_at

if TYPE_CHECKING:
    from app.container import Container

logger = logging.getLogger(__name__)


class JobOutcome(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    FAILED = "FAILED"
    NOT_CLAIMED = "NOT_CLAIMED"
    LEASE_LOST = "LEASE_LOST"  # another worker owns the job now; nothing recorded by us


class UnexpectedJobError(OrcaError):
    """Wraps a non-domain exception; retryable (bounded by max_attempts)."""

    code = "UNEXPECTED_ERROR"
    retryable = True


class NoHandlerError(OrcaError):
    code = "NO_JOB_HANDLER"
    retryable = False


def make_worker_id() -> str:
    """Cloud Run revision + host + random suffix (unique per process)."""
    revision = os.environ.get("K_REVISION", "local")
    host = socket.gethostname()[:40]
    return f"{revision}:{host}:{uuid.uuid4().hex[:12]}"[:255]


def normalize_error(exc: BaseException) -> OrcaError:
    if isinstance(exc, OrcaError):
        return exc
    if isinstance(exc, StaleDataError):
        return ConcurrencyConflict("optimistic lock conflict")
    if isinstance(exc, IntegrityError):
        if is_unique_violation(exc):
            return ConcurrencyConflict("uniqueness conflict (concurrent writer)")
        return IntegrityViolation("database integrity violation")
    return UnexpectedJobError(f"unexpected {type(exc).__name__}")


UNIQUE_VIOLATION = "23505"


def is_unique_violation(exc: IntegrityError) -> bool:
    """True only for SQLSTATE 23505 (asyncpg exposes ``sqlstate``, psycopg ``pgcode``)."""
    orig = exc.orig
    for attr in ("sqlstate", "pgcode"):
        if getattr(orig, attr, None) == UNIQUE_VIOLATION:
            return True
    inner = getattr(orig, "__cause__", None)
    return getattr(inner, "sqlstate", None) == UNIQUE_VIOLATION


class IntegrityViolation(OrcaError):
    """Non-unique integrity errors (FK / NOT NULL / CHECK) are bugs: permanent."""

    code = "INTEGRITY_VIOLATION"
    retryable = False


def error_summary(error: OrcaError) -> str:
    return f"{error.code}: {error.message}"[:2000]


class _LeaseLost(Exception):
    pass


class JobRunner:
    def __init__(self, container: Container, registry: Mapping[JobType, JobHandler], *,
                 worker_id: str | None = None, rng: random.Random | None = None,
                 heartbeat_interval: float | None = None) -> None:
        self._c = container
        self._registry = registry
        self.worker_id = worker_id or make_worker_id()
        self._rng = rng
        lease = container.settings.job_lease_seconds
        self._heartbeat = heartbeat_interval if heartbeat_interval is not None else lease / 3

    async def run(self, job_id: UUID) -> JobOutcome:
        with bind_context(job_id=str(job_id)):
            return await self._run(job_id)

    async def _heartbeat_loop(self, job_id: UUID, handler_task: asyncio.Task[None],
                              lost: asyncio.Event) -> None:
        """Renew the lease every ``lease/3`` while the handler runs. If the lease was lost
        (another worker reclaimed the job), cancel the handler: its open UoW rolls back, so
        nothing is committed by the stale worker."""
        c = self._c
        while not handler_task.done():
            await asyncio.sleep(self._heartbeat)
            if handler_task.done():
                return
            try:
                async with c.uow_factory() as uow:
                    ok = await uow.jobs.extend_lease(job_id, self.worker_id,
                                                     c.settings.job_lease_seconds)
                    await uow.commit()
            except Exception as exc:  # transient DB issue: keep working, retry next beat
                logger.warning("lease heartbeat failed", extra={"error_type": type(exc).__name__})
                continue
            if not ok:
                lost.set()
                handler_task.cancel()
                return

    async def _run_handler(self, handler: JobHandler, ctx: JobContext) -> None:
        async def _call() -> None:
            await handler.handle(ctx)

        task: asyncio.Task[None] = asyncio.create_task(_call())
        lost = asyncio.Event()
        beat = (asyncio.create_task(self._heartbeat_loop(ctx.job.id, task, lost))
                if self._heartbeat > 0 else None)
        try:
            await task
        except asyncio.CancelledError:
            if lost.is_set():
                raise _LeaseLost from None
            raise
        finally:
            if beat is not None:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)

    async def _run(self, job_id: UUID) -> JobOutcome:
        c = self._c
        async with c.uow_factory() as uow:
            row = await uow.jobs.claim(job_id, self.worker_id, c.settings.job_lease_seconds)
            if row is None:
                await uow.rollback()
                logger.info("job not claimable (done, not due, or leased elsewhere)")
                return JobOutcome.NOT_CLAIMED
            job = JobSnapshot.from_row(row)
            await uow.commit()

        log_extra = {"job_type": str(job.job_type), "attempt": job.attempts}
        ctx = JobContext(job=job, container=c, enqueuer=Enqueuer(c.clock))
        handler = self._registry.get(job.job_type)
        try:
            if handler is None:
                raise NoHandlerError(f"no handler registered for {job.job_type}")
            logger.info("job started", extra=log_extra)
            await self._run_handler(handler, ctx)
        except _LeaseLost:
            logger.warning("job lease lost; aborted without committing",
                           extra={**log_extra, "outcome": str(JobOutcome.LEASE_LOST)})
            ctx.enqueuer.discard()
            return JobOutcome.LEASE_LOST
        except Exception as exc:
            error = normalize_error(exc)
            outcome = await self._record_failure(ctx, error, handler)
            # Code/class only — never exc_info: SDK tracebacks may embed payloads.
            log = logger.warning if outcome == JobOutcome.RETRY_SCHEDULED else logger.error
            log("job failed", extra={**log_extra, "outcome": str(outcome),
                                     "error_code": error.code,
                                     "error_type": type(exc).__name__})
            await ctx.enqueuer.flush(c.dispatcher)
            return outcome

        try:
            async with c.uow_factory() as uow:
                await uow.jobs.complete(job.id, self.worker_id)
                await uow.commit()
        except ConcurrencyConflict:
            logger.warning("job completed but lease was lost; another worker owns it",
                           extra={**log_extra, "outcome": str(JobOutcome.LEASE_LOST)})
            await ctx.enqueuer.flush(c.dispatcher)
            return JobOutcome.LEASE_LOST
        await ctx.enqueuer.flush(c.dispatcher)
        logger.info("job succeeded", extra=log_extra)
        return JobOutcome.SUCCEEDED

    async def _record_failure(self, ctx: JobContext, error: OrcaError,
                              handler: JobHandler | None) -> JobOutcome:
        c = self._c
        job = ctx.job
        now = c.clock.now()
        retry_at = next_retry_at(error, attempts=job.attempts, max_attempts=job.max_attempts,
                                 now=now, settings=c.settings, rng=self._rng)
        try:
            async with c.uow_factory() as uow:
                await uow.jobs.fail(job.id, self.worker_id, error_summary(error),
                                    retry_at=retry_at)
                await uow.commit()
        except ConcurrencyConflict:
            # Not the lease holder any more: the owner records the outcome / runs hooks.
            return JobOutcome.LEASE_LOST
        if retry_at is not None:
            await safe_dispatch(c.dispatcher, job.id,
                                delay_seconds=(retry_at - now).total_seconds(),
                                dedupe_suffix=f"a{job.attempts + 1}")
            return JobOutcome.RETRY_SCHEDULED
        if handler is not None and handler.on_permanent_failure is not None:
            try:
                await handler.on_permanent_failure(ctx, error)
            except Exception as hook_exc:
                logger.error("permanent-failure hook failed",
                             extra={"job_type": str(job.job_type),
                                    "error_type": type(hook_exc).__name__})
        return JobOutcome.FAILED
