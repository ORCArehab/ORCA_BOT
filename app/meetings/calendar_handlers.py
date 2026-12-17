"""CALENDAR_SYNC and PROCESS_INVITATION handlers.

PROCESS_INVITATION runs in three phases so no Google API call happens while a DB transaction
is open: (1) upsert + policy + early transitions, (2) accept invitation / resolve Meet space,
(3) final transitions + ENSURE_MEET_SUBSCRIPTION. Every phase is idempotent, so a retry after
a crash between phases converges.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from app.core.exceptions import AuthorizationError, NotFoundError, TranscriptAccessDenied
from app.domain.enums import (
    AttendeeResponse,
    AuditAction,
    JobType,
    MeetingState,
    SkipReason,
)
from app.domain.lifecycle import PRE_MEETING_STATES, can_transition
from app.domain.models import CalendarEvent
from app.meetings.common import validation_error
from app.meetings.constants import (
    CALENDAR_WATCH_KIND,
    calendar_watch_target,
    key_invitation,
    key_meet_sub,
)
from app.meetings.lifecycle_service import MeetingLifecycle, append_audit, commit, state_of
from app.workers.jobs import JobContext

logger = logging.getLogger(__name__)

S = MeetingState


async def handle_calendar_sync(ctx: JobContext) -> None:
    c = ctx.container
    target = calendar_watch_target(c.settings.calendar_id)
    async with c.uow_factory() as uow:
        sub = await uow.subscriptions.get(CALENDAR_WATCH_KIND, target)
        sync_token = sub.sync_token if sub is not None else None

    result = await c.calendar.sync(sync_token)

    async with c.uow_factory() as uow:
        for event in result.events:
            await ctx.enqueuer.enqueue(
                uow, JobType.PROCESS_INVITATION, key_invitation(event),
                # The dial-in PIN/password are meeting-entry secrets: never persisted in job
                # payloads (PHONE_DIAL_IN re-reads them from Calendar at dial time).
                payload={"event": event.model_dump(
                    mode="json", exclude={"dial_in_pin", "dial_in_password"})},
            )
        if result.next_sync_token:
            await uow.subscriptions.save_sync_token(CALENDAR_WATCH_KIND, target,
                                                    result.next_sync_token)
        await commit(uow)
    logger.info("calendar sync processed", extra={
        "event_count": len(result.events), "full_sync": result.full_sync_performed})


TOMBSTONE_STATES = PRE_MEETING_STATES | {S.SKIPPED, S.CANCELLED}


def _domain(email: str | None) -> str | None:
    return email.rsplit("@", 1)[-1].lower() if email and "@" in email else None


def tombstone_event(event: CalendarEvent) -> CalendarEvent:
    """Strip meeting metadata from a rejected invitation before it is persisted."""
    return event.model_copy(update={
        "summary": None, "organizer_email": None, "creator_email": None, "attendees": (),
        "start": None, "end": None, "original_start_time": None, "meet_space_name": None,
        "meeting_code": None, "meet_uri": None, "conference_id": None, "attachments": (),
        "conference_platform": None, "dial_in_number": None, "dial_in_pin": None,
        "dial_in_password": None,
    })


@dataclass(slots=True)
class _Plan:
    instance_id: UUID
    accept: bool = False
    already_accepted: bool = False
    rescheduled: bool = False
    resolve_space: bool = False


def _is_stale(stored_updated: object, stored_seq: int, event: CalendarEvent) -> bool:
    if event.sequence < stored_seq:
        return True
    return bool(
        event.updated is not None and stored_updated is not None
        and event.updated < stored_updated  # type: ignore[operator]
        and event.sequence <= stored_seq
    )


async def handle_process_invitation(ctx: JobContext) -> None:
    c = ctx.container
    try:
        event = CalendarEvent.model_validate(ctx.job.payload.get("event"))
    except ValidationError as exc:
        raise validation_error(exc, "calendar event") from exc

    lifecycle = MeetingLifecycle(c.clock)
    caps = c.capabilities

    # ---- phase 1 --------------------------------------------------------------------------
    async with c.uow_factory() as uow:
        existing = await uow.meetings.get_instance_by_event_id(event.event_id)
        if existing is not None and _is_stale(existing.calendar_updated_at,
                                              existing.calendar_sequence, event):
            logger.info("stale calendar update ignored",
                        extra={"meeting_instance_id": str(existing.id)})
            return

        removed = event.status == "cancelled" or event.bot_response is None
        if removed:
            if existing is None:
                return  # never tracked; nothing to do
            st = state_of(existing)
            if can_transition(st, S.CANCELLED) and st != S.CANCELLED:
                why = "event_cancelled" if event.status == "cancelled" else "bot_removed"
                await lifecycle.transition(uow, existing, S.CANCELLED, reason=why)
                await commit(uow)
            return

        if event.bot_response == AttendeeResponse.DECLINED:
            if existing is not None and state_of(existing) in PRE_MEETING_STATES:
                await lifecycle.transition(uow, existing, S.SKIPPED, reason="bot_declined",
                                           skip_reason=str(SkipReason.BOT_DECLINED))
                await commit(uow)
            return

        decision = await c.policy.evaluate_invitation(event)
        sensitivity = c.policy.classify_sensitivity(event)
        old_times = ((existing.start_time, existing.end_time, existing.meeting_code)
                     if existing is not None else None)
        # Policy-denied invitations (external organizer, real-data guard, pilot allowlist,
        # no Meet link) are stored only as a minimal tombstone: no title, no people, no times,
        # no Meet coordinates — just ids, sequence/updated (idempotency) and the skip reason.
        tombstone = not decision.allowed and (
            existing is None or state_of(existing) in TOMBSTONE_STATES)
        stored_event = tombstone_event(event) if tombstone else event
        instance, created = await uow.meetings.upsert_from_event(
            stored_event, sensitivity=sensitivity,
            internal_domains=c.settings.all_internal_domains, bot_email=c.settings.bot_email,
        )
        if created:
            await append_audit(uow, c.clock, AuditAction.INVITATION_RECEIVED,
                               instance_id=instance.id,
                               details={"sensitivity": str(sensitivity)})
        if state_of(instance) == S.DISCOVERED:
            await lifecycle.transition(uow, instance, S.INVITED, reason="invitation_received")

        if not decision.allowed:
            if state_of(instance) in PRE_MEETING_STATES:
                code = decision.code or str(SkipReason.POLICY_DENIED)
                await lifecycle.transition(uow, instance, S.SKIPPED,
                                           reason=(decision.reason or code)[:255],
                                           skip_reason=code)
                await append_audit(uow, c.clock, AuditAction.INVITATION_REJECTED,
                                   instance_id=instance.id,
                                   details={"code": code,
                                            "organizer_domain": _domain(event.organizer_email)})
            await commit(uow)
            return

        if state_of(instance) in (S.SKIPPED, S.CANCELLED):
            await lifecycle.transition(uow, instance, S.INVITED, reason="re_evaluated")

        st = state_of(instance)
        if st not in PRE_MEETING_STATES:
            # Meeting already under way / processed: metadata refreshed by the upsert only.
            await commit(uow)
            return

        plan = _Plan(instance_id=instance.id)
        plan.accept = (st == S.INVITED and caps.modify_calendar
                       and c.settings.auto_accept_invitations
                       and event.bot_response == AttendeeResponse.NEEDS_ACTION)
        plan.already_accepted = event.bot_response == AttendeeResponse.ACCEPTED
        if old_times is not None and st == S.SCHEDULED:
            plan.rescheduled = (old_times[0], old_times[1]) != (event.start, event.end)
        code_changed = old_times is not None and old_times[2] != event.meeting_code
        plan.resolve_space = bool(event.meeting_code or event.meet_space_name) and (
            instance.meet_space_name is None or code_changed
        )
        await commit(uow)
    instance_id = plan.instance_id

    # ---- phase 2 (network, no open transaction) -------------------------------------------
    if plan.accept:
        await c.calendar.respond(event.event_id, AttendeeResponse.ACCEPTED)
    space: str | None = None
    if plan.resolve_space:
        space = event.meet_space_name
        if space is None and event.meeting_code:
            try:
                space = await c.meet.resolve_space(event.meeting_code)
            except (NotFoundError, AuthorizationError, TranscriptAccessDenied):
                space = None
        if space is None:
            logger.warning("could not resolve Meet space; relying on polling fallback",
                           extra={"meeting_instance_id": str(instance_id)})

    # ---- phase 3 --------------------------------------------------------------------------
    async with c.uow_factory() as uow:
        loaded = await uow.meetings.get_instance(instance_id, for_update=True)
        if loaded is None:
            return
        instance = loaded
        st = state_of(instance)
        if st == S.INVITED and plan.accept:
            await lifecycle.transition(uow, instance, S.ACCEPTED, reason="auto_accepted")
            await append_audit(uow, c.clock, AuditAction.INVITATION_ACCEPTED,
                               instance_id=instance.id)
        elif st == S.INVITED and plan.already_accepted:
            await lifecycle.transition(uow, instance, S.ACCEPTED, reason="already_accepted")
        st = state_of(instance)
        if st in (S.INVITED, S.ACCEPTED):
            await lifecycle.transition(uow, instance, S.SCHEDULED, reason="scheduled")
        elif st == S.SCHEDULED and plan.rescheduled:
            await lifecycle.transition(uow, instance, S.SCHEDULED, reason="rescheduled")
            instance.transcript_deadline_at = None

        if space is not None and instance.meet_space_name != space:
            instance.meet_space_name = space
        if state_of(instance) == S.SCHEDULED:
            # Phone dial-in transcription (no-op unless enabled; reschedules get a new job).
            from app.meetings.phone_handlers import maybe_schedule_dial_in

            await maybe_schedule_dial_in(ctx, uow, instance, event)
        if state_of(instance) == S.SCHEDULED and instance.meet_space_name:
            await ctx.enqueuer.enqueue(
                uow, JobType.ENSURE_MEET_SUBSCRIPTION, key_meet_sub(instance.meet_space_name),
                meeting_instance_id=instance.id,
                payload={"space_name": instance.meet_space_name},
            )
        await commit(uow)
