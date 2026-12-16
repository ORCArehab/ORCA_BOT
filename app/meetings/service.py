"""Meeting application services used by the HTTP API: reconciliation, scheduler-triggered
jobs, per-meeting authorized reads, review (approve/reject) and operator retry."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.exceptions import (
    AuthorizationError,
    ConcurrencyConflict,
    InvalidStateTransition,
    NotFoundError,
)
from app.database.models import MeetingInstance, MeetingSummary
from app.domain.enums import (
    AuditAction,
    DeliveryStatus,
    JobStatus,
    JobType,
    MeetingPermission,
    MeetingState,
    Role,
    SkipReason,
    SummaryStatus,
)
from app.domain.models import AuditRecord, MeetingInstanceView, Principal
from app.domain.ports import UnitOfWork
from app.meetings.common import fail_instance, ref_source_id
from app.meetings.constants import (
    NOTICE_PROCESSING_FAILED,
    key_analyze,
    key_calendar_sync_sched,
    key_check_transcript,
    key_distribute,
    key_hourly,
)
from app.meetings.lifecycle_service import (
    MeetingLifecycle,
    append_audit,
    commit,
    state_of,
    to_view,
)
from app.workers.dispatchers import safe_dispatch
from app.workers.jobs import Enqueuer

if TYPE_CHECKING:
    from app.container import Container

logger = logging.getLogger(__name__)

S = MeetingState
OPERATOR_ROLES = frozenset({Role.ADMIN, Role.IT})
SUMMARY_REJECTED = str(SkipReason.SUMMARY_REJECTED)


# ---------------------------------------------------------------------------------------------
# Reconciliation (Cloud Scheduler)
# ---------------------------------------------------------------------------------------------


async def reconcile(c: Container) -> dict[str, int]:
    """Idempotent safety net: enqueue a calendar sync, re-dispatch due jobs (incl. expired
    leases), move ended meetings to AWAITING_TRANSCRIPT, flag stale SENDING deliveries."""
    now = c.clock.now()
    enq = Enqueuer(c.clock)
    stats = {"calendar_sync_enqueued": 0, "jobs_redispatched": 0, "instances_ended": 0,
             "conflicts": 0, "orphaned_failures": 0, "stale_deliveries": 0}

    async with c.uow_factory() as uow:
        _, created = await enq.enqueue(uow, JobType.CALENDAR_SYNC, key_calendar_sync_sched(now))
        await commit(uow)
    stats["calendar_sync_enqueued"] = int(created)
    fresh = {job_id for job_id, _ in enq.pending}
    await enq.flush(c.dispatcher)

    async with c.uow_factory() as uow:
        due = [(j.id, j.attempts) for j in await uow.jobs.list_due(limit=200)]
    stamp = f"{now:%Y%m%d%H%M}"
    for job_id, attempts in due:
        if job_id in fresh:
            continue
        if await safe_dispatch(c.dispatcher, job_id, dedupe_suffix=f"a{attempts}-rc{stamp}"):
            stats["jobs_redispatched"] += 1

    async with c.uow_factory() as uow:
        candidates = await uow.meetings.list_in_states([S.SCHEDULED, S.IN_PROGRESS], limit=1000)
        ended = [i.id for i in candidates if i.end_time is not None and i.end_time <= now]
    lifecycle = MeetingLifecycle(c.clock)
    wait = timedelta(hours=c.settings.transcript_wait_max_hours)
    for iid in ended:
        try:
            async with c.uow_factory() as uow:
                inst = await uow.meetings.get_instance(iid, for_update=True)
                if (inst is None or state_of(inst) not in (S.SCHEDULED, S.IN_PROGRESS)
                        or inst.end_time is None or inst.end_time > now):
                    continue
                inst.transcript_deadline_at = inst.end_time + wait
                await lifecycle.transition(uow, inst, S.AWAITING_TRANSCRIPT,
                                           reason="end_time_passed")
                await enq.enqueue(uow, JobType.CHECK_TRANSCRIPT,
                                  key_check_transcript(iid, 0), meeting_instance_id=iid)
                await commit(uow)
            stats["instances_ended"] += 1
        except ConcurrencyConflict:
            enq.discard()
            stats["conflicts"] += 1
            continue
        await enq.flush(c.dispatcher)

    stats["orphaned_failures"] = await sweep_orphaned_failures(c)
    stats["stale_deliveries"] = await flag_stale_deliveries(c)
    logger.info("reconcile completed", extra={"stats": stats})
    return stats


# State → the job type that drives it forward (and the failure handling that applies).
_DRIVING_JOB: dict[MeetingState, JobType] = {
    S.TRANSCRIPT_READY: JobType.ANALYZE_MEETING,
    S.PROCESSING: JobType.ANALYZE_MEETING,
    S.DISTRIBUTING: JobType.DISTRIBUTE_SUMMARY,
}
_ACTIVE_JOB_STATES = frozenset({JobStatus.PENDING, JobStatus.RUNNING,
                                JobStatus.RETRY_SCHEDULED})


async def sweep_orphaned_failures(c: Container) -> int:
    """A job whose lease expires on its LAST attempt is marked FAILED by ``claim`` without
    the permanent-failure hook. Instances left in TRANSCRIPT_READY/PROCESSING/DISTRIBUTING
    whose latest driving job FAILED and that have no active job get the same handling
    (FAILED + one PROCESSING_FAILED notice). Idempotent: the transition happens once."""
    async with c.uow_factory() as uow:
        list_for_instance = getattr(uow.jobs, "list_for_instance", None)
        if not callable(list_for_instance):
            return 0
        orphans: list[tuple[UUID, MeetingState, str]] = []
        for inst in await uow.meetings.list_in_states(list(_DRIVING_JOB), limit=500):
            st = state_of(inst)
            jobs = list(await list_for_instance(inst.id))
            if any(j.status in _ACTIVE_JOB_STATES for j in jobs):
                continue
            driving = [j for j in jobs if j.job_type == _DRIVING_JOB[st]]
            if driving and driving[-1].status == JobStatus.FAILED:
                orphans.append((inst.id, st, str(driving[-1].job_type)))
    count = 0
    for iid, st, job_type in orphans:
        audit = AuditAction.AI_ANALYSIS_FAILED if st != S.DISTRIBUTING else None
        try:
            moved = await fail_instance(c, iid, allowed_from={st}, error_code="JOB_ABANDONED",
                                        job_type=job_type, audit_action=audit,
                                        notice=NOTICE_PROCESSING_FAILED)
        except ConcurrencyConflict:
            continue
        count += int(moved)
    return count


async def flag_stale_deliveries(c: Container) -> int:
    """SENDING rows older than the job lease are NOT resent (ARCHITECTURE §6): they are
    surfaced as structured warnings (``stale_sending_delivery``) for operator review. Uses
    A3's ``DeliveryRepository.list_stuck_sending`` when available (not yet in ports.py)."""
    cutoff = c.clock.now() - timedelta(seconds=c.settings.job_lease_seconds)
    stale: list[Any] = []
    async with c.uow_factory() as uow:
        list_stuck = getattr(uow.deliveries, "list_stuck_sending", None)
        if callable(list_stuck):
            stale = list(await list_stuck(older_than=cutoff, limit=200))
        else:
            instances = await uow.meetings.list_in_states([S.DISTRIBUTING],
                                                          updated_before=cutoff, limit=100)
            for inst in instances:
                summary = await uow.summaries.get_latest(inst.id)
                if summary is None:
                    continue
                stale.extend(
                    d for d in await uow.deliveries.list_for_summary(summary.id)
                    if d.status == DeliveryStatus.SENDING and d.updated_at is not None
                    and d.updated_at < cutoff)
    for d in stale:
        logger.warning("stale SENDING delivery requires operator review", extra={
            "event": "stale_sending_delivery", "delivery_id": str(d.id),
            "channel": str(d.channel), "meeting_instance_id": str(d.meeting_instance_id)})
    return len(stale)


async def enqueue_maintenance(c: Container, job_type: JobType) -> tuple[UUID, bool]:
    """Scheduler entry point for RENEW_SUBSCRIPTIONS / RETENTION_SWEEP (hourly dedupe)."""
    enq = Enqueuer(c.clock)
    async with c.uow_factory() as uow:
        job, created = await enq.enqueue(uow, job_type, key_hourly(str(job_type), c.clock.now()))
        job_id = job.id
        await commit(uow)
    await enq.flush(c.dispatcher)
    return job_id, created


# ---------------------------------------------------------------------------------------------
# Authorized reads
# ---------------------------------------------------------------------------------------------


async def _deny(c: Container, principal: Principal, iid: UUID, permission: MeetingPermission,
                reason: str) -> None:
    """Audit a denial in its own transaction (the request's transaction rolls back)."""
    try:
        await c.audit.record(AuditRecord(
            action=AuditAction.ACCESS_DENIED, actor=principal.email, meeting_instance_id=iid,
            details={"permission": str(permission), "reason": reason[:200]},
            occurred_at=c.clock.now()))
    except Exception as exc:
        logger.warning("audit of access denial failed", extra={"error_type": type(exc).__name__})


# Permissions that make a meeting's *existence* visible to a principal (status-level access).
STATUS_PERMISSIONS: tuple[MeetingPermission, ...] = (MeetingPermission.VIEW_SUMMARY,
                                                     MeetingPermission.MANAGE)


async def authorize(c: Container, uow: UnitOfWork, principal: Principal, iid: UUID,
                    permissions: MeetingPermission | Sequence[MeetingPermission], *,
                    for_update: bool = False) -> MeetingInstance:
    """Allow if the principal holds ANY of ``permissions`` (checked directly — e.g. ADMIN/IT
    hold MANAGE on HR/CLINICAL meetings without VIEW_SUMMARY). Otherwise 403 when they hold
    some status-level permission (VIEW_SUMMARY or MANAGE), else 404 so that meetings the
    principal has no relationship with are not disclosed."""
    wanted = ((permissions,) if isinstance(permissions, MeetingPermission)
              else tuple(permissions))
    inst = await uow.meetings.get_instance(iid, for_update=for_update)
    if inst is None or inst.deleted_at is not None:
        raise NotFoundError("meeting not found")
    participants = await uow.meetings.list_participants(iid)
    reason = "denied"
    for perm in wanted:
        decision = await c.policy.check_meeting_access(principal, inst, participants, perm)
        if decision.allowed:
            return inst
        reason = decision.reason
    for perm in STATUS_PERMISSIONS:
        if perm in wanted:
            continue
        if (await c.policy.check_meeting_access(principal, inst, participants, perm)).allowed:
            await _deny(c, principal, iid, wanted[0], reason)
            raise AuthorizationError("not permitted for this meeting")
    await _deny(c, principal, iid, wanted[0], reason)
    raise NotFoundError("meeting not found")


RESTRICTED_TITLE = "[restricted]"


async def _status_view(c: Container, principal: Principal, inst: MeetingInstance,
                       participants: Sequence[Any]) -> MeetingInstanceView | None:
    """Status view if the principal holds VIEW_SUMMARY or MANAGE; None otherwise. MANAGE-only
    principals (e.g. ADMIN/IT on HR/CLINICAL meetings) get the title redacted."""
    view = await c.policy.check_meeting_access(principal, inst, participants,
                                               MeetingPermission.VIEW_SUMMARY)
    if view.allowed:
        return to_view(inst)
    manage = await c.policy.check_meeting_access(principal, inst, participants,
                                                 MeetingPermission.MANAGE)
    if manage.allowed:
        return to_view(inst).model_copy(update={"title": RESTRICTED_TITLE})
    return None


async def list_meetings(c: Container, principal: Principal, *,
                        states: Sequence[MeetingState] | None, limit: int
                        ) -> list[MeetingInstanceView]:
    out: list[MeetingInstanceView] = []
    async with c.uow_factory() as uow:
        rows = await uow.meetings.list_in_states(list(states or list(MeetingState)),
                                                 limit=min(1000, limit * 5))
        for inst in rows:
            if inst.deleted_at is not None:
                continue
            participants = await uow.meetings.list_participants(inst.id)
            item = await _status_view(c, principal, inst, participants)
            if item is not None:
                out.append(item)
            if len(out) >= limit:
                break
    out.sort(key=lambda v: (v.start is None, v.start), reverse=True)
    return out


async def get_meeting(c: Container, principal: Principal, iid: UUID) -> MeetingInstanceView:
    async with c.uow_factory() as uow:
        inst = await authorize(c, uow, principal, iid, STATUS_PERMISSIONS)
        view = await _status_view(c, principal, inst,
                                  await uow.meetings.list_participants(iid))
        assert view is not None  # authorize() guarantees a status permission
        return view


@dataclass(frozen=True, slots=True)
class SummaryView:
    id: UUID
    meeting_instance_id: UUID
    revision: int
    status: str
    analysis: dict[str, Any]
    provider: str
    model: str
    prompt_version: str
    warnings: list[str]
    reviewed_by: str | None
    reviewed_at: Any
    created_at: Any


def _summary_view(s: MeetingSummary) -> SummaryView:
    return SummaryView(
        id=s.id, meeting_instance_id=s.meeting_instance_id, revision=s.revision,
        status=str(s.status), analysis=dict(s.analysis or {}), provider=s.provider,
        model=s.model, prompt_version=s.prompt_version, warnings=list(s.warnings or []),
        reviewed_by=s.reviewed_by, reviewed_at=s.reviewed_at, created_at=s.created_at,
    )


async def get_summary(c: Container, principal: Principal, iid: UUID) -> SummaryView:
    """Approved summaries need VIEW_SUMMARY; drafts / pending / rejected ones are visible
    only to principals with APPROVE_SUMMARY (otherwise 404)."""
    async with c.uow_factory() as uow:
        inst = await authorize(c, uow, principal, iid, MeetingPermission.VIEW_SUMMARY)
        summary = await uow.summaries.get_latest(iid)
        if summary is None:
            raise NotFoundError("summary not found")
        if summary.status != SummaryStatus.APPROVED:
            participants = await uow.meetings.list_participants(iid)
            d = await c.policy.check_meeting_access(principal, inst, participants,
                                                    MeetingPermission.APPROVE_SUMMARY)
            if not d.allowed:
                raise NotFoundError("summary not found")
        await append_audit(uow, c.clock, AuditAction.SUMMARY_VIEWED, actor=principal.email,
                           instance_id=iid, target=str(summary.id))
        view = _summary_view(summary)
        await commit(uow)
        return view


# ---------------------------------------------------------------------------------------------
# Review and retry
# ---------------------------------------------------------------------------------------------


async def _pending_summary(uow: UnitOfWork, inst: MeetingInstance,
                           expected_id: UUID | None) -> MeetingSummary:
    if state_of(inst) != S.PENDING_REVIEW:
        raise InvalidStateTransition("meeting is not awaiting review")
    summary = await uow.summaries.get_latest(inst.id)
    if summary is None or summary.status != SummaryStatus.PENDING_REVIEW:
        raise InvalidStateTransition("no summary is pending review")
    if expected_id is not None and summary.id != expected_id:
        raise ConcurrencyConflict("a newer summary revision exists; reload and review again")
    return summary


async def approve_summary(c: Container, principal: Principal, iid: UUID, *,
                          summary_id: UUID | None = None) -> tuple[MeetingInstanceView, UUID]:
    enq = Enqueuer(c.clock)
    async with c.uow_factory() as uow:
        inst = await authorize(c, uow, principal, iid, MeetingPermission.APPROVE_SUMMARY,
                               for_update=True)
        summary = await _pending_summary(uow, inst, summary_id)
        await uow.summaries.set_status(summary.id, str(SummaryStatus.APPROVED),
                                       reviewed_by=principal.email)
        await append_audit(uow, c.clock, AuditAction.SUMMARY_APPROVED, actor=principal.email,
                           instance_id=iid, target=str(summary.id),
                           details={"revision": summary.revision})
        await MeetingLifecycle(c.clock).transition(uow, inst, S.DISTRIBUTING,
                                                   reason="approved", actor=principal.email)
        await enq.enqueue(uow, JobType.DISTRIBUTE_SUMMARY, key_distribute(summary.id),
                          meeting_instance_id=iid, payload={"summary_id": str(summary.id)})
        view = to_view(inst)
        sid = summary.id
        await commit(uow)
    await enq.flush(c.dispatcher)
    return view, sid


async def reject_summary(c: Container, principal: Principal, iid: UUID, *,
                         summary_id: UUID | None = None, reason: str | None = None
                         ) -> tuple[MeetingInstanceView, UUID]:
    async with c.uow_factory() as uow:
        inst = await authorize(c, uow, principal, iid, MeetingPermission.APPROVE_SUMMARY,
                               for_update=True)
        summary = await _pending_summary(uow, inst, summary_id)
        await uow.summaries.set_status(summary.id, str(SummaryStatus.REJECTED),
                                       reviewed_by=principal.email)
        details: dict[str, Any] = {"revision": summary.revision}
        if reason:
            details["reason"] = c.redactor.redact(reason[:500])
        await append_audit(uow, c.clock, AuditAction.SUMMARY_REJECTED, actor=principal.email,
                           instance_id=iid, target=str(summary.id), details=details)
        await MeetingLifecycle(c.clock).transition(uow, inst, S.SKIPPED,
                                                   reason="summary_rejected",
                                                   skip_reason=SUMMARY_REJECTED,
                                                   actor=principal.email)
        view = to_view(inst)
        sid = summary.id
        await commit(uow)
    return view, sid


async def retry_meeting(c: Container, principal: Principal, iid: UUID) -> MeetingInstanceView:
    """ADMIN/IT only. FAILED → re-enter the pipeline at the furthest safe point."""
    if not (principal.roles & OPERATOR_ROLES):
        raise AuthorizationError("retry requires ADMIN or IT role")
    now = c.clock.now()
    suffix = f"retry-{now:%Y%m%d%H%M%S}"
    enq = Enqueuer(c.clock)
    lifecycle = MeetingLifecycle(c.clock)
    async with c.uow_factory() as uow:
        inst = await authorize(c, uow, principal, iid, MeetingPermission.MANAGE,
                               for_update=True)
        if state_of(inst) != S.FAILED:
            raise InvalidStateTransition("only FAILED meetings can be retried")
        summary = await uow.summaries.get_latest(iid)
        ref = await uow.transcripts.get_ref(iid)
        if summary is not None and summary.status == SummaryStatus.APPROVED:
            await lifecycle.transition(uow, inst, S.DISTRIBUTING, reason="operator_retry",
                                       actor=principal.email)
            await enq.enqueue(uow, JobType.DISTRIBUTE_SUMMARY, key_distribute(summary.id, suffix),
                              meeting_instance_id=iid, payload={"summary_id": str(summary.id)})
        elif ref is not None:
            await lifecycle.transition(uow, inst, S.TRANSCRIPT_READY, reason="operator_retry",
                                       actor=principal.email)
            await enq.enqueue(uow, JobType.ANALYZE_MEETING,
                              key_analyze(iid, ref_source_id(ref), suffix),
                              meeting_instance_id=iid)
        else:
            inst.transcript_deadline_at = now + timedelta(
                hours=c.settings.transcript_wait_max_hours)
            await lifecycle.transition(uow, inst, S.AWAITING_TRANSCRIPT, reason="operator_retry",
                                       actor=principal.email)
            await enq.enqueue(uow, JobType.CHECK_TRANSCRIPT, key_check_transcript(iid, suffix),
                              meeting_instance_id=iid)
        view = (await _status_view(c, principal, inst,
                                   await uow.meetings.list_participants(iid))
                or to_view(inst).model_copy(update={"title": RESTRICTED_TITLE}))
        await commit(uow)
    await enq.flush(c.dispatcher)
    return view


async def preview_summary(c: Container, principal: Principal, iid: UUID) -> dict[str, Any]:
    """Reviewer preview of the rendered recap (email + Chat) and the planned recipients for
    the latest summary. Requires APPROVE_SUMMARY. Nothing is sent."""
    from app.notifications.preview import NotificationPreviewer

    async with c.uow_factory() as uow:
        await authorize(c, uow, principal, iid, MeetingPermission.APPROVE_SUMMARY)
        summary = await uow.summaries.get_latest(iid)
        if summary is None:
            raise NotFoundError("summary not found")
        summary_id = summary.id
        await append_audit(uow, c.clock, AuditAction.SUMMARY_VIEWED, actor=principal.email,
                           instance_id=iid, target=str(summary_id),
                           details={"preview": True})
        await commit(uow)
    previewer = NotificationPreviewer(
        c.settings, capabilities=c.capabilities, uow_factory=c.uow_factory, policy=c.policy,
        chat=c.chat, timezone=c.settings.default_timezone)
    preview = await previewer.preview(summary_id, viewer_email=principal.email)
    return preview.as_dict()
