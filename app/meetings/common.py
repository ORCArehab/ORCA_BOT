"""Helpers shared by the meeting job handlers."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import ValidationError

from app.core.exceptions import OrcaError
from app.database.models import MeetingInstance
from app.domain.enums import AuditAction, MeetingState, SkipReason
from app.domain.lifecycle import can_transition
from app.domain.models import TranscriptRef
from app.meetings.constants import WINDOW_AFTER_END_MINUTES, WINDOW_BEFORE_START_MINUTES
from app.meetings.lifecycle_service import (
    MeetingLifecycle,
    append_audit,
    commit,
    state_of,
)
from app.workers.jobs import JobContext

if TYPE_CHECKING:
    from app.container import Container

logger = logging.getLogger(__name__)


class InvalidJobPayload(OrcaError):
    code = "INVALID_JOB_PAYLOAD"
    retryable = False


def require_instance_id(ctx: JobContext) -> UUID:
    iid = ctx.job.meeting_instance_id
    if iid is None:
        raw = ctx.job.payload.get("instance_id")
        try:
            iid = UUID(str(raw)) if raw else None
        except ValueError:
            iid = None
    if iid is None:
        raise InvalidJobPayload("job has no meeting_instance_id")
    return iid


def payload_uuid(payload: dict[str, Any], key: str) -> UUID:
    try:
        return UUID(str(payload[key]))
    except (KeyError, ValueError) as exc:
        raise InvalidJobPayload(f"payload field '{key}' missing or invalid") from exc


def validation_error(exc: ValidationError, what: str) -> InvalidJobPayload:
    # Never include the payload (may contain meeting metadata) in the message.
    return InvalidJobPayload(f"invalid {what} payload ({exc.error_count()} errors)")


def ref_source_id(ref: TranscriptRef) -> str:
    return ref.transcript_name or ref.docs_document_id or ref.conference_record_name or "ref"


def conference_from_transcript_name(name: str | None) -> str | None:
    # "conferenceRecords/{c}/transcripts/{t}" -> "conferenceRecords/{c}"
    if not name or "/transcripts/" not in name:
        return None
    return name.split("/transcripts/", 1)[0]


def select_instance_for_conference(
    candidates: Sequence[MeetingInstance], conference_start: datetime, *,
    before_minutes: int = WINDOW_BEFORE_START_MINUTES,
    after_minutes: int = WINDOW_AFTER_END_MINUTES,
) -> MeetingInstance | None:
    """Pick the instance whose scheduled window (start-30m … end+60m) contains the conference
    start; closest scheduled start wins (ARCHITECTURE §4). Never matches by space alone."""
    eligible: list[MeetingInstance] = []
    for inst in candidates:
        if inst.deleted_at is not None or inst.start_time is None:
            continue
        end = inst.end_time or inst.start_time
        lo = inst.start_time - timedelta(minutes=before_minutes)
        hi = end + timedelta(minutes=after_minutes)
        if lo <= conference_start <= hi:
            eligible.append(inst)
    if not eligible:
        return None
    return min(
        eligible,
        key=lambda i: (abs((i.start_time - conference_start).total_seconds())  # type: ignore[operator]
                       , i.calendar_event_id),
    )


async def skip_with_notice(
    ctx: JobContext, instance_id: UUID, *, allowed_from: Collection[MeetingState],
    skip_reason: SkipReason, notice: str | None, audit_action: AuditAction | None = None,
    reason: str | None = None,
) -> bool:
    """Move an instance to SKIPPED (if in ``allowed_from``) and send the organizer notice.
    The notice is (re)sent when the instance is already SKIPPED for the same reason, so a
    retry after a notifier failure still delivers it (the notifier is idempotent)."""
    c = ctx.container
    lifecycle = MeetingLifecycle(c.clock)
    notify = False
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(instance_id, for_update=True)
        if inst is None:
            return False
        st = state_of(inst)
        if st in allowed_from and can_transition(st, MeetingState.SKIPPED):
            await lifecycle.transition(uow, inst, MeetingState.SKIPPED,
                                       reason=reason or str(skip_reason),
                                       skip_reason=str(skip_reason))
            if audit_action is not None:
                await append_audit(uow, c.clock, audit_action, instance_id=instance_id,
                                   details={"skip_reason": str(skip_reason)})
            await commit(uow)
            notify = True
        elif st == MeetingState.SKIPPED and inst.skip_reason == str(skip_reason):
            notify = True
    if notify and notice is not None:
        await c.organizer_notifier.notify_organizer(instance_id, notice)
    return notify


async def fail_instance(c: Container, instance_id: UUID, *,
                        allowed_from: Collection[MeetingState], error_code: str, job_type: str,
                        audit_action: AuditAction | None = None,
                        notice: str | None = None) -> bool:
    """Permanent-failure handling: move the instance to FAILED and notify the organizer once.
    Idempotent: the notice is sent only by the call that performed the transition."""
    moved = False
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(instance_id, for_update=True)
        if inst is None:
            return False
        st = state_of(inst)
        if st in allowed_from and can_transition(st, MeetingState.FAILED):
            await MeetingLifecycle(c.clock).transition(uow, inst, MeetingState.FAILED,
                                                       reason=error_code)
            if audit_action is not None:
                await append_audit(uow, c.clock, audit_action, instance_id=instance_id,
                                   details={"error_code": error_code, "job_type": job_type})
            await commit(uow)
            moved = True
    if moved and notice is not None:
        try:
            await c.organizer_notifier.notify_organizer(instance_id, notice)
        except Exception as exc:
            logger.warning("organizer notice failed", extra={
                "meeting_instance_id": str(instance_id), "error_type": type(exc).__name__})
    return moved
