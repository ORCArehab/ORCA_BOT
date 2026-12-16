"""``SummaryDistributionService`` — implements :class:`app.domain.ports.SummaryDistributor`.

Exactly-once-ish delivery per (summary, channel, recipient):

``get_or_create`` (unique idempotency key) -> final? skip -> suppressed? ``mark_suppressed``
-> ``claim_for_send`` (CAS to SENDING) -> commit -> send (outside any transaction) ->
``mark_sent`` | ``mark_failed(next_attempt_at=...)``.

A second ``distribute()`` therefore never re-sends a SENT row, and after a partial failure only
the failed channel/recipient is retried. Retries use exponential backoff via
``next_attempt_at``; when attempts are exhausted (or the error is permanent) the row is marked
failed with ``next_attempt_at=None`` which the repository records as ``ABANDONED`` and a
``DELIVERY_FAILED`` audit event is written.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import NotFoundError, OrcaError, PermanentDeliveryError, PolicyDenied
from app.domain.enums import (
    AuditAction,
    DeliveryChannel,
    DeliveryStatus,
    MeetingPermission,
    SummaryStatus,
)
from app.domain.models import (
    AuditRecord,
    CalendarAttendee,
    ChatMessage,
    DeliveryResult,
    EmailMessage,
    MeetingAnalysis,
    MeetingContext,
    Principal,
    Recipient,
    TranscriptRef,
)
from app.domain.modes import Capabilities
from app.domain.ports import (
    AuditLogger,
    ChatSender,
    Clock,
    EmailSender,
    MeetingPolicy,
    UnitOfWorkFactory,
)
from app.integrations.google_chat.sender import request_id_for
from app.notifications.common import (
    ACTOR,
    DEFAULT_TIMEZONE,
    FINAL_STATUSES,
    backoff_at,
    meeting_context,
    recap_url,
    safe_transcript_url,
    suppression_reason,
)
from app.notifications.recipients import RecipientPlanner
from app.notifications.rendering import RecapContext, render_recap_chat, render_recap_email

if TYPE_CHECKING:
    from app.database.models import MeetingInstance, MeetingSummary, NotificationDelivery

logger = logging.getLogger(__name__)


def approval_required(settings: Settings, caps: Capabilities) -> bool:
    return caps.require_approval or settings.require_manual_approval


def distributable_statuses(settings: Settings, caps: Capabilities) -> frozenset[SummaryStatus]:
    """APPROVED always; PENDING_REVIEW only when no approval is required (auto-approval).
    DRAFT and REJECTED are never distributable."""
    if approval_required(settings, caps):
        return frozenset({SummaryStatus.APPROVED})
    return frozenset({SummaryStatus.APPROVED, SummaryStatus.PENDING_REVIEW})


@dataclass(frozen=True, slots=True)
class LoadedSummary:
    summary: MeetingSummary
    instance: MeetingInstance
    participants: tuple[CalendarAttendee, ...]
    transcript_ref: TranscriptRef | None
    analysis: MeetingAnalysis
    context: MeetingContext


async def load_summary(uow_factory: UnitOfWorkFactory, summary_id: UUID, *,
                       timezone: str = DEFAULT_TIMEZONE) -> LoadedSummary:
    async with uow_factory() as uow:
        summary = await uow.summaries.get(summary_id)
        if summary is None:
            raise NotFoundError("summary not found")
        instance = await uow.meetings.get_instance(summary.meeting_instance_id)
        if instance is None:
            raise NotFoundError("meeting instance not found")
        participants = tuple(await uow.meetings.list_participants(instance.id))
        ref = await uow.transcripts.get_ref(instance.id)
    try:
        analysis = MeetingAnalysis.model_validate(summary.analysis)
    except ValidationError as exc:
        raise PermanentDeliveryError("stored analysis failed validation") from exc
    ctx = meeting_context(instance, participants, timezone)
    return LoadedSummary(summary, instance, participants, ref, analysis, ctx)


class SummaryDistributionService:
    def __init__(
        self,
        settings: Settings,
        *,
        capabilities: Capabilities,
        uow_factory: UnitOfWorkFactory,
        policy: MeetingPolicy,
        audit: AuditLogger,
        clock: Clock,
        email: EmailSender,
        chat: ChatSender,
        max_attempts: int | None = None,
        timezone: str = DEFAULT_TIMEZONE,
    ) -> None:
        self._s = settings
        self._caps = capabilities
        self._uow = uow_factory
        self._policy = policy
        self._audit = audit
        self._clock = clock
        self._email = email
        self._chat = chat
        self._max_attempts = max_attempts or settings.job_max_attempts
        self._tz = timezone
        self._planner = RecipientPlanner(settings, capabilities, policy, chat, audit)

    # ------------------------------------------------------------------------------------
    async def distribute(self, summary_id: UUID) -> bool:
        loaded = await load_summary(self._uow, summary_id, timezone=self._tz)
        status = SummaryStatus(loaded.summary.status)
        if status not in distributable_statuses(self._s, self._caps):
            await self._audit.record(AuditRecord(
                action=AuditAction.DELIVERY_SUPPRESSED, actor=ACTOR,
                meeting_instance_id=loaded.instance.id, target=str(summary_id),
                details={"reason": f"summary status {status.value} is not distributable"},
            ))
            raise PolicyDenied(f"summary status {status.value} is not distributable")

        plan = await self._planner.plan(loaded.context, loaded.participants,
                                        extra_audit={"summary_id": str(summary_id)})
        allowed_keys = {(r.channel, r.address) for r in plan.allowed}
        allowed_keys |= {(r.channel, r.address) for r in plan.deferred}
        await self._suppress_revoked(summary_id, loaded.instance.id, allowed_keys)

        for r in plan.allowed:
            await self._deliver(loaded, r)

        async with self._uow() as uow:
            rows = await uow.deliveries.list_for_summary(summary_id)
        complete = not plan.deferred and all(
            DeliveryStatus(row.status) in FINAL_STATUSES for row in rows
        )
        logger.info("summary distribution pass", extra={
            "summary_id": str(summary_id), "deliveries": len(rows),
            "denied": len(plan.denied), "deferred": len(plan.deferred), "complete": complete})
        return complete

    # ------------------------------------------------------------------------------------
    async def _suppress_revoked(self, summary_id: UUID, instance_id: UUID,
                                allowed: set[tuple[DeliveryChannel, str]]) -> None:
        """Rows created on an earlier pass whose recipient is no longer authorized must never
        be sent: finalize them as SUPPRESSED."""
        async with self._uow() as uow:
            rows = await uow.deliveries.list_for_summary(summary_id)
            changed = False
            for row in rows:
                key = (DeliveryChannel(row.channel), row.recipient)
                if (DeliveryStatus(row.status) not in FINAL_STATUSES
                        and DeliveryStatus(row.status) != DeliveryStatus.SENDING
                        and key not in allowed):
                    await uow.deliveries.mark_suppressed(row.id, "recipient no longer authorized")
                    changed = True
            if changed:
                await uow.commit()

    async def _audit_delivery(self, action: AuditAction, instance_id: UUID, r: Recipient,
                              **details: Any) -> None:
        await self._audit.record(AuditRecord(
            action=action, actor=ACTOR, meeting_instance_id=instance_id, target=r.address,
            details={"channel": r.channel.value, **details},
        ))

    async def _deliver(self, loaded: LoadedSummary, r: Recipient) -> None:
        summary_id = loaded.summary.id
        instance_id = loaded.instance.id
        reason = suppression_reason(self._s, self._caps, r.channel)
        async with self._uow() as uow:
            row = await uow.deliveries.get_or_create(summary_id, instance_id, r.channel,
                                                     r.address, kind="SUMMARY")
            if DeliveryStatus(row.status) in FINAL_STATUSES:
                await uow.commit()
                return
            if reason is not None:
                await uow.deliveries.mark_suppressed(row.id, reason)
                await uow.commit()
                await self._audit_delivery(AuditAction.DELIVERY_SUPPRESSED, instance_id, r,
                                           reason=reason, summary_id=str(summary_id))
                return
            prior_attempts = row.attempts or 0
            claimed = await uow.deliveries.claim_for_send(row.id)
            await uow.commit()
        if claimed is None:  # SENDING elsewhere, or FAILED but not yet due
            return
        attempts = max(claimed.attempts or 0, prior_attempts + 1)

        try:
            result = await self._send(loaded, r, claimed)
        except OrcaError as exc:
            await self._record_failure(claimed, instance_id, r, exc.code, exc.retryable,
                                       attempts, exc.retry_after_seconds, str(summary_id))
            return
        except Exception as exc:  # unexpected adapter bug: retry later, never crash the pass
            logger.exception("unexpected delivery error", extra={"channel": r.channel.value})
            await self._record_failure(claimed, instance_id, r, type(exc).__name__, True,
                                       attempts, None, str(summary_id))
            return
        async with self._uow() as uow:
            await uow.deliveries.mark_sent(claimed.id, result.provider_message_id)
            await uow.commit()
        await self._audit_delivery(AuditAction.DELIVERY_SENT, instance_id, r,
                                   summary_id=str(summary_id), attempts=attempts)

    async def _record_failure(self, row: NotificationDelivery, instance_id: UUID, r: Recipient,
                              code: str, retryable: bool, attempts: int,
                              retry_after: float | None, summary_id: str) -> None:
        give_up = (not retryable) or attempts >= self._max_attempts
        next_at = None if give_up else backoff_at(self._clock.now(), attempts, self._s,
                                                  retry_after)
        async with self._uow() as uow:
            await uow.deliveries.mark_failed(row.id, code, next_attempt_at=next_at)
            await uow.commit()
        if give_up:
            await self._audit_delivery(AuditAction.DELIVERY_FAILED, instance_id, r,
                                       summary_id=summary_id, error=code, attempts=attempts,
                                       abandoned=True)
        logger.warning("delivery failed", extra={
            "channel": r.channel.value, "error": code, "attempts": attempts,
            "abandoned": give_up})

    # ------------------------------------------------------------------------------------
    async def _transcript_link_for(self, loaded: LoadedSummary, email: str) -> str | None:
        url = safe_transcript_url(loaded.transcript_ref.export_uri if loaded.transcript_ref
                                  else None)
        if url is None:
            return None
        decision = await self._policy.check_meeting_access(
            Principal(email=email), loaded.instance, loaded.participants,
            MeetingPermission.VIEW_TRANSCRIPT,
        )
        return url if decision.allowed else None

    async def _send(self, loaded: LoadedSummary, r: Recipient, row: NotificationDelivery
                    ) -> DeliveryResult:
        ctx = loaded.context
        base = RecapContext(
            meeting_instance_id=ctx.meeting_instance_id, title=ctx.title, start=ctx.start,
            end=ctx.end, organizer_email=ctx.organizer_email, attendees=ctx.attendees,
            timezone=ctx.timezone, recap_url=recap_url(self._s, ctx.meeting_instance_id),
        )
        if r.channel == DeliveryChannel.EMAIL:
            link = await self._transcript_link_for(loaded, r.address)
            rendered = render_recap_email(loaded.analysis, replace(base, transcript_url=link))
            return await self._email.send(EmailMessage(
                to=(r.address,), subject=rendered.subject, html_body=rendered.html_body,
                text_body=rendered.text_body, idempotency_key=row.idempotency_key,
            ))
        chat = render_recap_chat(loaded.analysis, base, card_id=f"recap-{loaded.summary.id}")
        return await self._chat.post(ChatMessage(
            space=r.address, text=chat.text, cards_v2=chat.cards_v2,
            request_id=request_id_for(row.idempotency_key),
            thread_key=f"orca-recap-{ctx.meeting_instance_id}",
        ))


__all__ = ["SummaryDistributionService", "approval_required", "distributable_statuses",
           "load_summary"]
