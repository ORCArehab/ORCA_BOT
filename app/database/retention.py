"""Retention sweep, data deletion on request, and processing-history queries (Agent 3).

All functions run inside the caller's UnitOfWork and never commit: the caller does
``await uow.commit()`` (one transaction per sweep / deletion, so it is all-or-nothing).

Retention rules (settings, ARCHITECTURE §11):

* transcript content past ``content_expires_at`` -> content NULLed, ``purged_at`` set
  (the Google reference row is kept); one TRANSCRIPT_PURGED audit event per instance.
* summaries with ``expires_at <= now`` -- or, when ``expires_at`` is NULL, created more than
  ``summary_retention_days`` ago -> deleted (decisions, action items and SUMMARY deliveries
  cascade via FK ON DELETE CASCADE).
* system notices (deliveries with no summary) and finished jobs older than
  ``summary_retention_days`` -> deleted.
* audit events older than ``audit_retention_days`` -> deleted.
* meeting metadata: every live instance left without any summary (its summaries just expired,
  or it ended more than ``summary_retention_days`` ago without one) is scrubbed to a tombstone
  (title NULL, ``deleted_at`` set, participants / explicit permissions / transcript refs /
  notices deleted, open jobs cancelled) with a DATA_DELETED audit event; ``meetings.title`` is
  NULLed once a series has no live instance left.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.database.models import (
    AuditEvent,
    Meeting,
    MeetingInstance,
    MeetingParticipant,
    MeetingPermissionRow,
    MeetingSummary,
    MeetingTranscript,
    NotificationDelivery,
    ProcessingJob,
    WorkspaceSubscription,
)
from app.domain.enums import AuditAction, JobStatus
from app.domain.models import AuditRecord
from app.domain.ports import UnitOfWork

RETENTION_ACTOR = "system:retention"
_FINAL_JOBS = (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED)


@dataclass(frozen=True, slots=True)
class RetentionReport:
    transcripts_purged: int = 0
    summaries_deleted: int = 0
    notices_deleted: int = 0
    jobs_deleted: int = 0
    audit_events_deleted: int = 0
    instances_scrubbed: int = 0
    series_titles_scrubbed: int = 0
    ran_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "transcripts_purged": self.transcripts_purged,
            "summaries_deleted": self.summaries_deleted,
            "notices_deleted": self.notices_deleted,
            "jobs_deleted": self.jobs_deleted,
            "audit_events_deleted": self.audit_events_deleted,
            "instances_scrubbed": self.instances_scrubbed,
            "series_titles_scrubbed": self.series_titles_scrubbed,
            "ran_at": self.ran_at.isoformat() if self.ran_at else None,
        }


@dataclass(frozen=True, slots=True)
class DeletionReport:
    instance_id: UUID
    hard: bool
    transcripts_deleted: int = 0
    summaries_deleted: int = 0
    deliveries_deleted: int = 0
    participants_deleted: int = 0
    permissions_deleted: int = 0
    jobs_cancelled: int = 0


@dataclass(frozen=True, slots=True)
class ProcessingHistory:
    instance_id: UUID
    audit_events: tuple[AuditEvent, ...] = field(default_factory=tuple)
    jobs: tuple[ProcessingJob, ...] = field(default_factory=tuple)


def _session(uow: UnitOfWork) -> AsyncSession:
    session = getattr(uow, "session", None)
    if not isinstance(session, AsyncSession):
        raise TypeError("retention helpers require app.database.uow.SqlAlchemyUnitOfWork")
    return session


async def _count_delete(session: AsyncSession, stmt: Any) -> int:
    result = await session.execute(stmt.execution_options(synchronize_session=False))
    return len(result.all())


async def _scrub_instance(session: AsyncSession, instance_id: UUID, when: datetime, *,
                          hard: bool, state_reason: str) -> dict[str, int]:
    """Remove everything personal/derived for one instance. Soft: keep a tombstone row
    (deleted_at set, title NULL) so calendar sync never re-processes it. Hard: delete it."""

    def by_instance(model: Any) -> Any:
        return delete(model).where(model.meeting_instance_id == instance_id).returning(model.id)

    deliveries = await _count_delete(session, by_instance(NotificationDelivery))
    summaries = await _count_delete(session, by_instance(MeetingSummary))
    transcripts = await _count_delete(session, by_instance(MeetingTranscript))
    permissions = await _count_delete(session, by_instance(MeetingPermissionRow))
    participants = await _count_delete(session, by_instance(MeetingParticipant))
    jobs_cancelled = len(
        (
            await session.execute(
                update(ProcessingJob)
                .where(
                    ProcessingJob.meeting_instance_id == instance_id,
                    ProcessingJob.status.not_in(_FINAL_JOBS),
                )
                .values(
                    status=JobStatus.CANCELLED,
                    locked_by=None,
                    locked_until=None,
                    completed_at=when,
                    last_error="meeting data deleted",
                    updated_at=when,
                )
                .returning(ProcessingJob.id)
                .execution_options(synchronize_session=False)
            )
        ).all()
    )
    await session.execute(
        update(WorkspaceSubscription)
        .where(WorkspaceSubscription.meeting_instance_id == instance_id)
        .values(meeting_instance_id=None, updated_at=when)
        .execution_options(synchronize_session=False)
    )
    if hard:
        await session.execute(
            delete(MeetingInstance)
            .where(MeetingInstance.id == instance_id)
            .execution_options(synchronize_session=False)
        )
    else:
        await session.execute(
            update(MeetingInstance)
            .where(MeetingInstance.id == instance_id)
            .values(
                deleted_at=func.coalesce(MeetingInstance.deleted_at, when),
                title=None,
                state_reason=state_reason,
                version=MeetingInstance.version + 1,
                updated_at=when,
            )
            .execution_options(synchronize_session=False)
        )
    return {
        "transcripts_deleted": transcripts,
        "summaries_deleted": summaries,
        "deliveries_deleted": deliveries,
        "participants_deleted": participants,
        "permissions_deleted": permissions,
        "jobs_cancelled": jobs_cancelled,
    }


async def _scrub_orphan_series_titles(session: AsyncSession, when: datetime, *,
                                      meeting_id: UUID | None = None) -> int:
    """NULL ``meetings.title`` for series with no live (non-tombstoned) instance left."""
    live = (
        select(MeetingInstance.id)
        .where(MeetingInstance.meeting_id == Meeting.id, MeetingInstance.deleted_at.is_(None))
        .exists()
    )
    stmt = update(Meeting).where(Meeting.title.is_not(None), ~live)
    if meeting_id is not None:
        stmt = stmt.where(Meeting.id == meeting_id)
    result = await session.execute(
        stmt.values(title=None, updated_at=when)
        .returning(Meeting.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


async def run_retention(uow: UnitOfWork, now: datetime, settings: Settings) -> RetentionReport:
    session = _session(uow)
    summary_cutoff = now - timedelta(days=settings.summary_retention_days)
    audit_cutoff = now - timedelta(days=settings.audit_retention_days)

    # 1. transcript content
    purged = list(
        (
            await session.scalars(
                update(MeetingTranscript)
                .where(
                    MeetingTranscript.content.is_not(None),
                    MeetingTranscript.content_expires_at <= now,
                )
                .values(content=None, purged_at=now, updated_at=now)
                .returning(MeetingTranscript.meeting_instance_id)
                .execution_options(synchronize_session=False)
            )
        ).all()
    )
    for instance_id in sorted(set(purged), key=str):
        await uow.audit.append(
            AuditRecord(
                action=AuditAction.TRANSCRIPT_PURGED,
                actor=RETENTION_ACTOR,
                meeting_instance_id=instance_id,
                details={"reason": "retention_expired"},
                occurred_at=now,
            )
        )

    # 2. summaries (children cascade)
    expired_for = list(
        (
            await session.scalars(
                delete(MeetingSummary)
                .where(
                    or_(
                        MeetingSummary.expires_at <= now,
                        and_(
                            MeetingSummary.expires_at.is_(None),
                            MeetingSummary.created_at <= summary_cutoff,
                        ),
                    )
                )
                .returning(MeetingSummary.meeting_instance_id)
                .execution_options(synchronize_session=False)
            )
        ).all()
    )
    summaries_deleted = len(expired_for)

    # 2b. meeting metadata (titles, participants, permissions): an instance whose summaries
    # are all gone -- because they just expired, or because the meeting ended longer ago than
    # summary_retention_days without ever getting one -- is scrubbed to a tombstone.
    has_summary = (
        select(MeetingSummary.id)
        .where(MeetingSummary.meeting_instance_id == MeetingInstance.id)
        .exists()
    )
    old = func.coalesce(
        MeetingInstance.end_time, MeetingInstance.start_time, MeetingInstance.created_at
    ) <= summary_cutoff
    conds = [old]
    if expired_for:
        conds.append(MeetingInstance.id.in_(set(expired_for)))
    to_scrub = list(
        (
            await session.scalars(
                select(MeetingInstance.id)
                .where(MeetingInstance.deleted_at.is_(None), ~has_summary, or_(*conds))
                .order_by(MeetingInstance.id)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    for instance_id in to_scrub:
        counts = await _scrub_instance(session, instance_id, now, hard=False,
                                       state_reason="retention expired")
        await uow.audit.append(
            AuditRecord(
                action=AuditAction.DATA_DELETED,
                actor=RETENTION_ACTOR,
                meeting_instance_id=instance_id,
                target=f"meeting_instance:{instance_id}",
                details={"mode": "retention", **counts},
                occurred_at=now,
            )
        )
    series_scrubbed = await _scrub_orphan_series_titles(session, now)
    session.expunge_all()

    # 3. system notices without a summary
    notices_deleted = await _count_delete(
        session,
        delete(NotificationDelivery)
        .where(
            NotificationDelivery.summary_id.is_(None),
            NotificationDelivery.created_at <= summary_cutoff,
        )
        .returning(NotificationDelivery.id),
    )

    # 4. finished jobs
    jobs_deleted = await _count_delete(
        session,
        delete(ProcessingJob)
        .where(
            ProcessingJob.status.in_(_FINAL_JOBS),
            ProcessingJob.updated_at <= summary_cutoff,
        )
        .returning(ProcessingJob.id),
    )

    # 5. audit events
    audit_deleted = await _count_delete(
        session,
        delete(AuditEvent).where(AuditEvent.occurred_at < audit_cutoff).returning(AuditEvent.id),
    )

    report = RetentionReport(
        transcripts_purged=len(purged),
        summaries_deleted=summaries_deleted,
        notices_deleted=notices_deleted,
        jobs_deleted=jobs_deleted,
        audit_events_deleted=audit_deleted,
        instances_scrubbed=len(to_scrub),
        series_titles_scrubbed=series_scrubbed,
        ran_at=now,
    )
    if any((len(purged), summaries_deleted, notices_deleted, jobs_deleted, audit_deleted,
            len(to_scrub), series_scrubbed)):
        await uow.audit.append(
            AuditRecord(
                action=AuditAction.DATA_DELETED,
                actor=RETENTION_ACTOR,
                target="retention_sweep",
                details=report.as_dict(),
                occurred_at=now,
            )
        )
    return report


async def delete_meeting_data(
    uow: UnitOfWork,
    instance_id: UUID,
    actor: str,
    *,
    hard: bool = False,
    reason: str | None = None,
    now: datetime | None = None,
) -> DeletionReport:
    """Delete the data ORCA AI holds for one meeting instance on request.

    Soft (default): transcripts, summaries (+decisions/action items), deliveries, participants
    and explicit permissions are deleted; pending jobs are cancelled; the instance row is kept
    as a tombstone (``deleted_at`` set, title scrubbed) so calendar sync does not re-discover
    and re-process it. Hard: the instance row itself is deleted (everything cascades); a later
    calendar sync may re-create it as a new DISCOVERED instance.

    Always writes a DATA_DELETED audit event (audit rows are kept; they hold no content).
    """
    session = _session(uow)
    clock = getattr(uow, "clock", None)
    when = now or (clock.now() if clock is not None else datetime.now(UTC))
    meeting_id = (
        await session.execute(
            select(MeetingInstance.meeting_id)
            .where(MeetingInstance.id == instance_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if meeting_id is None:
        raise NotFoundError(f"meeting instance {instance_id} not found")

    counts = await _scrub_instance(session, instance_id, when, hard=hard,
                                   state_reason="data deleted on request")
    await _scrub_orphan_series_titles(session, when, meeting_id=meeting_id)
    # Identity-map objects for this instance are now stale.
    session.expunge_all()

    report = DeletionReport(instance_id=instance_id, hard=hard, **counts)
    transcripts, summaries, deliveries = (
        counts["transcripts_deleted"], counts["summaries_deleted"], counts["deliveries_deleted"])
    participants, permissions, jobs_cancelled = (
        counts["participants_deleted"], counts["permissions_deleted"], counts["jobs_cancelled"])
    await uow.audit.append(
        AuditRecord(
            action=AuditAction.DATA_DELETED,
            actor=actor,
            meeting_instance_id=instance_id,
            target=f"meeting_instance:{instance_id}",
            details={
                "mode": "hard" if hard else "soft",
                "reason": (reason or "")[:255] or None,
                "transcripts": transcripts,
                "summaries": summaries,
                "deliveries": deliveries,
                "participants": participants,
                "permissions": permissions,
                "jobs_cancelled": jobs_cancelled,
            },
            occurred_at=when,
        )
    )
    return report


async def get_processing_history(uow: UnitOfWork, instance_id: UUID) -> ProcessingHistory:
    """Meeting processing history = audit events + processing jobs, oldest first."""
    session = _session(uow)
    events = (
        await session.scalars(
            select(AuditEvent)
            .where(AuditEvent.meeting_instance_id == instance_id)
            .order_by(AuditEvent.occurred_at, AuditEvent.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    jobs = (
        await session.scalars(
            select(ProcessingJob)
            .where(ProcessingJob.meeting_instance_id == instance_id)
            .order_by(ProcessingJob.created_at, ProcessingJob.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    return ProcessingHistory(instance_id=instance_id, audit_events=tuple(events), jobs=tuple(jobs))
