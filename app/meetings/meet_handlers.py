"""ENSURE_MEET_SUBSCRIPTION and HANDLE_MEET_EVENT handlers.

Meet events are associated with a meeting *instance* by (space, conference start time within
the instance window) — never by space alone — and a conference record is bound to at most one
instance. Duplicate and out-of-order deliveries are tolerated:

* duplicate ``conference.started`` → already bound → no-op;
* ``transcript.fileGenerated`` before ``conference.started`` → binds the record and moves the
  instance straight to TRANSCRIPT_READY (SCHEDULED/IN_PROGRESS/AWAITING_TRANSCRIPT allowed);
* events for CANCELLED/SKIPPED/COMPLETED/FAILED instances are ignored.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import ValidationError

from app.core.exceptions import AuthorizationError, NotFoundError, TranscriptAccessDenied
from app.database.models import MeetingInstance
from app.domain.enums import JobType, MeetingState, TranscriptSourceKind
from app.domain.models import ParsedMeetEvent, TranscriptRef, WorkspaceEvent
from app.domain.ports import UnitOfWork
from app.meetings.common import (
    InvalidJobPayload,
    conference_from_transcript_name,
    select_instance_for_conference,
    validation_error,
)
from app.meetings.constants import (
    KIND_CONFERENCE_STARTED,
    KIND_TRANSCRIPT_FILE_GENERATED,
    MEET_EVENT_TYPES,
    MEET_EVENTS_KIND,
    SPACE_SEARCH_TOLERANCE_MINUTES,
    key_analyze,
    meet_target,
)
from app.meetings.lifecycle_service import MeetingLifecycle, commit, state_of
from app.workers.jobs import JobContext

if TYPE_CHECKING:
    from app.container import Container

logger = logging.getLogger(__name__)

S = MeetingState
IGNORED_STATES = frozenset({S.CANCELLED, S.SKIPPED, S.COMPLETED, S.FAILED})
TRANSCRIPT_READY_FROM = frozenset({S.SCHEDULED, S.IN_PROGRESS, S.AWAITING_TRANSCRIPT})
SUBSCRIPTION_MIN_REMAINING = timedelta(hours=1)


# ---------------------------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------------------------


async def ensure_meet_subscription(c: Container, space_name: str, *,
                                   instance_id: UUID | None = None,
                                   min_remaining: timedelta = SUBSCRIPTION_MIN_REMAINING) -> str:
    """Create (or renew if expiring) the Workspace Events subscription for a Meet space.
    Returns one of: disabled | ok | renewed | created."""
    if not c.capabilities.create_subscriptions:
        return "disabled"
    target = meet_target(space_name)
    now = c.clock.now()
    async with c.uow_factory() as uow:
        sub = await uow.subscriptions.get(MEET_EVENTS_KIND, target)
        external_id = sub.external_id if sub is not None and sub.active else None
        expires_at = sub.expires_at if sub is not None else None
    if external_id and (expires_at is None or expires_at > now + min_remaining):
        return "ok"
    outcome = "created"
    info = None
    if external_id:
        try:
            info = await c.workspace_events.renew_subscription(external_id)
            outcome = "renewed"
        except NotFoundError:
            info = None
    if info is None:
        info = await c.workspace_events.create_subscription(
            target, MEET_EVENT_TYPES, c.settings.workspace_events_topic
        )
    async with c.uow_factory() as uow:
        await uow.subscriptions.upsert(MEET_EVENTS_KIND, target, external_id=info.name,
                                       expires_at=info.expire_time,
                                       meeting_instance_id=instance_id)
        await commit(uow)
    logger.info("meet subscription ensured", extra={"outcome": outcome})
    return outcome


async def handle_ensure_meet_subscription(ctx: JobContext) -> None:
    space = ctx.job.payload.get("space_name")
    if not isinstance(space, str) or not space.startswith("spaces/"):
        raise InvalidJobPayload("payload.space_name must be 'spaces/{id}'")
    await ensure_meet_subscription(ctx.container, space,
                                   instance_id=ctx.job.meeting_instance_id)


# ---------------------------------------------------------------------------------------------
# Meet events
# ---------------------------------------------------------------------------------------------

_PARSED_FIELDS = frozenset(ParsedMeetEvent.model_fields)


def parse_meet_event_payload(payload: dict[str, Any]) -> ParsedMeetEvent:
    """Accepts a flat ``WorkspaceEvent`` dict (what A2's webhook enqueues), ``{"event":
    WorkspaceEvent}``, ``{"parsed": ParsedMeetEvent}`` or a flat ParsedMeetEvent dict.
    WorkspaceEvents are normalized with A2's ``parse_workspace_event``."""
    try:
        if isinstance(payload.get("parsed"), dict):
            return ParsedMeetEvent.model_validate(payload["parsed"])
        if "kind" in payload:
            return ParsedMeetEvent.model_validate(
                {k: v for k, v in payload.items() if k in _PARSED_FIELDS})
        raw_event: Any = payload.get("event") if isinstance(payload.get("event"), dict) \
            else (payload if "event_type" in payload else None)
        if isinstance(raw_event, dict):
            from app.integrations.google_meet.events import parse_workspace_event

            return parse_workspace_event(WorkspaceEvent.model_validate(raw_event))
    except ValidationError as exc:
        raise validation_error(exc, "meet event") from exc
    raise InvalidJobPayload("unrecognized meet event payload")


async def _resolve_conference(c: Container, ev: ParsedMeetEvent
                              ) -> tuple[str | None, str | None, datetime | None]:
    record_name = ev.conference_record_name or conference_from_transcript_name(
        ev.transcript_name)
    space, start = ev.space_name, None
    if record_name:
        try:
            rec = await c.meet.get_conference_record(record_name)
        except (NotFoundError, AuthorizationError, TranscriptAccessDenied):
            rec = None
        if rec is not None:
            space, start = rec.space_name, rec.start_time
    return record_name, space, start or ev.occurred_at


async def _locate_instance(uow: UnitOfWork, record_name: str, space: str | None,
                           start: datetime | None) -> MeetingInstance | None:
    if not space or start is None:
        return None
    candidates = await uow.meetings.find_instances_for_space(
        space, around=start, tolerance_minutes=SPACE_SEARCH_TOLERANCE_MINUTES)
    for inst in candidates:
        if inst.conference_record_name == record_name:
            return inst
    return select_instance_for_conference(candidates, start)


async def handle_meet_event(ctx: JobContext) -> None:
    c = ctx.container
    ev = parse_meet_event_payload(ctx.job.payload)
    if ev.kind not in (KIND_CONFERENCE_STARTED, KIND_TRANSCRIPT_FILE_GENERATED):
        logger.info("meet event kind ignored", extra={"kind": ev.kind})
        return
    record_name, space, start = await _resolve_conference(c, ev)
    if not record_name:
        logger.warning("meet event without conference record ignored", extra={"kind": ev.kind})
        return
    lifecycle = MeetingLifecycle(c.clock)

    async with c.uow_factory() as uow:
        inst = await _locate_instance(uow, record_name, space, start)
        if inst is None:
            logger.info("no meeting instance matches conference", extra={"kind": ev.kind})
            return
        st = state_of(inst)
        if st in IGNORED_STATES:
            logger.info("meet event for inactive instance ignored",
                        extra={"meeting_instance_id": str(inst.id), "state": str(st)})
            return
        if inst.conference_record_name not in (None, record_name):
            logger.info("instance already bound to another conference; event ignored",
                        extra={"meeting_instance_id": str(inst.id)})
            return
        if inst.conference_record_name is None and not await uow.meetings.bind_conference_record(
                inst, record_name):
            # Bound to ANOTHER instance (never steal): ignore, do not retry.
            logger.info("conference record already bound to another instance; ignored",
                        extra={"meeting_instance_id": str(inst.id)})
            return

        if ev.kind == KIND_CONFERENCE_STARTED:
            if st == S.SCHEDULED:
                await lifecycle.transition(uow, inst, S.IN_PROGRESS, reason="conference_started")
        elif st in TRANSCRIPT_READY_FROM:
            ref = TranscriptRef(source=TranscriptSourceKind.MEET_API,
                                conference_record_name=record_name,
                                transcript_name=ev.transcript_name, state="FILE_GENERATED")
            await uow.transcripts.upsert_ref(inst.id, ref)
            await lifecycle.transition(uow, inst, S.TRANSCRIPT_READY,
                                       reason="transcript_file_generated")
            await ctx.enqueuer.enqueue(
                uow, JobType.ANALYZE_MEETING,
                key_analyze(inst.id, ev.transcript_name or record_name),
                meeting_instance_id=inst.id,
                payload={"transcript_name": ev.transcript_name},
            )
        else:
            logger.info("duplicate transcript event ignored",
                        extra={"meeting_instance_id": str(inst.id), "state": str(st)})
        await commit(uow)
