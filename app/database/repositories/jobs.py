"""Durable job queue repository (processing_jobs is the source of truth)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConcurrencyConflict, NotFoundError
from app.database.models import ProcessingJob
from app.database.repositories.base import FRESH, SqlAlchemyRepository, clip
from app.domain.enums import JobStatus, JobType
from app.domain.ports import Clock

_CLAIMABLE = (JobStatus.PENDING, JobStatus.RETRY_SCHEDULED)
_FINAL = (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED)
MAX_IDEMPOTENCY_KEY = 512


def _due(now: datetime) -> ColumnElement[bool]:
    return or_(
        and_(ProcessingJob.status.in_(_CLAIMABLE), ProcessingJob.run_after <= now),
        and_(ProcessingJob.status == JobStatus.RUNNING, ProcessingJob.locked_until < now),
    )


class SqlAlchemyJobRepository(SqlAlchemyRepository):
    def __init__(self, session: AsyncSession, clock: Clock, *, default_max_attempts: int = 6
                 ) -> None:
        super().__init__(session, clock)
        self.default_max_attempts = default_max_attempts

    async def enqueue(self, job_type: JobType, idempotency_key: str, *,
                      meeting_instance_id: UUID | None = None,
                      payload: dict[str, Any] | None = None,
                      run_after: datetime | None = None,
                      max_attempts: int | None = None) -> tuple[ProcessingJob, bool]:
        """``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING *``; on conflict the
        existing row is returned with ``created=False`` (its type/payload are NOT changed)."""
        if not idempotency_key or len(idempotency_key) > MAX_IDEMPOTENCY_KEY:
            raise ValueError("idempotency_key must be 1..512 characters")
        now = self.now()
        stmt = (
            pg_insert(ProcessingJob)
            .values(
                id=uuid.uuid4(),
                job_type=job_type,
                idempotency_key=idempotency_key,
                meeting_instance_id=meeting_instance_id,
                payload=dict(payload or {}),
                status=JobStatus.PENDING,
                attempts=0,
                max_attempts=max_attempts or self.default_max_attempts,
                run_after=run_after or now,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[ProcessingJob.idempotency_key])
            .returning(ProcessingJob)
        )
        job = (
            await self.session.scalars(stmt, execution_options={"populate_existing": True})
        ).one_or_none()
        if job is not None:
            return job, True
        existing = (
            await self.session.scalars(
                select(ProcessingJob)
                .where(ProcessingJob.idempotency_key == idempotency_key)
                .execution_options(populate_existing=True)
            )
        ).one()
        return existing, False

    async def claim(self, job_id: UUID, worker_id: str, lease_seconds: int
                    ) -> ProcessingJob | None:
        """Single atomic ``UPDATE ... WHERE <due> AND attempts < max_attempts RETURNING``.

        Concurrent claimers block on the row lock; READ COMMITTED re-checks the WHERE clause
        on the committed row, so exactly one wins. A due job whose attempts are exhausted
        (e.g. it crashed with the lease held on its last attempt) is marked FAILED here.
        """
        now = self.now()
        stmt = (
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                _due(now),
                ProcessingJob.attempts < ProcessingJob.max_attempts,
            )
            .values(
                status=JobStatus.RUNNING,
                attempts=ProcessingJob.attempts + 1,
                locked_by=clip(worker_id, 255),
                locked_until=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
            .returning(ProcessingJob)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        job = (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()
        if job is not None:
            return job
        exhausted = (
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                _due(now),
                ProcessingJob.attempts >= ProcessingJob.max_attempts,
            )
            .values(
                status=JobStatus.FAILED,
                locked_by=None,
                locked_until=None,
                completed_at=now,
                last_error="attempts exhausted (lease expired or retry budget used up)",
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.execute(exhausted)
        return None

    async def _finish(self, job_id: UUID, worker_id: str, values: dict[str, Any],
                      final_status: JobStatus) -> None:
        stmt = (
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                ProcessingJob.status == JobStatus.RUNNING,
                ProcessingJob.locked_by == worker_id,
            )
            .values(locked_by=None, locked_until=None, updated_at=self.now(), **values)
            .returning(ProcessingJob.id)
            .execution_options(synchronize_session=False)
        )
        if (await self.session.execute(stmt)).first() is not None:
            return
        current = (
            await self.session.execute(
                select(ProcessingJob.status, ProcessingJob.locked_by).where(
                    ProcessingJob.id == job_id
                )
            )
        ).first()
        if current is None:
            raise NotFoundError(f"job {job_id} not found")
        if current.status == final_status and final_status in _FINAL:
            return  # idempotent repeat
        raise ConcurrencyConflict(
            f"job {job_id} lease not held by this worker (status={current.status})"
        )

    async def complete(self, job_id: UUID, worker_id: str) -> None:
        """RUNNING (held by worker_id) -> SUCCEEDED. Raises ConcurrencyConflict if the lease
        was lost (another worker reclaimed the job)."""
        await self._finish(
            job_id, worker_id,
            {"status": JobStatus.SUCCEEDED, "completed_at": self.now(), "last_error": None},
            JobStatus.SUCCEEDED,
        )

    async def fail(self, job_id: UUID, worker_id: str, error: str, *,
                   retry_at: datetime | None) -> None:
        """retry_at=None => permanent FAILED; else RETRY_SCHEDULED with run_after=retry_at.
        ``error`` must be a sanitized message (no transcript text / secrets)."""
        if retry_at is None:
            values: dict[str, Any] = {
                "status": JobStatus.FAILED,
                "completed_at": self.now(),
                "last_error": clip(error, 2048),
            }
            target = JobStatus.FAILED
        else:
            values = {
                "status": JobStatus.RETRY_SCHEDULED,
                "run_after": retry_at,
                "last_error": clip(error, 2048),
            }
            target = JobStatus.RETRY_SCHEDULED
        await self._finish(job_id, worker_id, values, target)

    async def list_due(self, *, limit: int = 100) -> Sequence[ProcessingJob]:
        stmt = (
            select(ProcessingJob)
            .where(_due(self.now()))
            .order_by(ProcessingJob.run_after, ProcessingJob.id)
            .limit(limit)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def get(self, job_id: UUID) -> ProcessingJob | None:
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.id == job_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    # ---- extras (not in the port) ------------------------------------------------------
    async def extend_lease(self, job_id: UUID, worker_id: str, lease_seconds: int) -> bool:
        """Heartbeat for long handlers: push ``locked_until`` to now + lease_seconds while the
        lease is still held by ``worker_id``. False => lease lost (stop work, do not commit)."""
        now = self.now()
        stmt = (
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                ProcessingJob.status == JobStatus.RUNNING,
                ProcessingJob.locked_by == worker_id,
                ProcessingJob.locked_until >= now,
            )
            .values(locked_until=now + timedelta(seconds=lease_seconds), updated_at=now)
            .returning(ProcessingJob.id)
            .execution_options(synchronize_session=False)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def list_for_instance(self, instance_id: UUID) -> Sequence[ProcessingJob]:
        stmt = (
            select(ProcessingJob)
            .where(ProcessingJob.meeting_instance_id == instance_id)
            .order_by(ProcessingJob.created_at, ProcessingJob.id)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def cancel_for_instance(self, instance_id: UUID, *, reason: str) -> int:
        """Cancel every not-yet-finished job of an instance (used by data deletion)."""
        now = self.now()
        stmt = (
            update(ProcessingJob)
            .where(
                ProcessingJob.meeting_instance_id == instance_id,
                ProcessingJob.status.not_in(_FINAL),
            )
            .values(
                status=JobStatus.CANCELLED,
                locked_by=None,
                locked_until=None,
                completed_at=now,
                last_error=clip(reason, 2048),
                updated_at=now,
            )
            .returning(ProcessingJob.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self.session.execute(stmt)).all())
