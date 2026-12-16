"""``OrganizerNoticeService`` — implements :class:`app.domain.ports.OrganizerNotifier`.

Controlled system notices sent ONLY to the meeting organizer, by email:

* ``NO_TRANSCRIPT`` — explains that transcription must be enabled and how,
* ``TRANSCRIPT_ACCESS_DENIED``,
* ``PROCESSING_FAILED``.

Idempotent per (instance, kind) through the delivery table (``kind`` is part of the
idempotency key). Obeys the same mode / delivery / dry-run / channel gates as summaries, the
same policy (``authorize_recipients``) and the PILOT recipient allowlist. Retryable failures
raise so the calling job retries; after ``max_attempts`` the row is ABANDONED and audited.
"""

from __future__ import annotations

import logging
from uuid import UUID

from app.core.config import Settings
from app.core.exceptions import DeliveryError, NotFoundError, OrcaError
from app.domain.enums import AuditAction, DeliveryChannel, DeliveryStatus
from app.domain.models import AuditRecord, EmailMessage
from app.domain.modes import Capabilities
from app.domain.ports import (
    AuditLogger,
    ChatSender,
    Clock,
    EmailSender,
    MeetingPolicy,
    UnitOfWorkFactory,
)
from app.notifications.common import (
    ACTOR,
    DEFAULT_TIMEZONE,
    FINAL_STATUSES,
    backoff_at,
    meeting_context,
    suppression_reason,
)
from app.notifications.recipients import RecipientPlanner
from app.notifications.rendering import NOTICE_KINDS, RecapContext, render_organizer_notice

logger = logging.getLogger(__name__)


class OrganizerNoticeService:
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
        self._audit = audit
        self._clock = clock
        self._email = email
        self._max_attempts = max_attempts or settings.job_max_attempts
        self._tz = timezone
        self._policy = policy
        # Chat is never used for notices (spaces are excluded from the candidate list).
        self._chat = chat
        # Organizer only: evaluated alone, regardless of recipient_policy / chat allowlist.
        self._org_only_settings = settings.model_copy(
            update={"recipient_policy": "ORGANIZER_ONLY", "chat_space_allowlist": []})

    async def notify_organizer(self, instance_id: UUID, notice: str) -> None:
        if notice not in NOTICE_KINDS:
            raise ValueError(f"unknown organizer notice {notice!r}")
        async with self._uow() as uow:
            instance = await uow.meetings.get_instance(instance_id)
            if instance is None:
                raise NotFoundError("meeting instance not found")
            participants = tuple(await uow.meetings.list_participants(instance_id))
        ctx = meeting_context(instance, participants, self._tz)
        planner = RecipientPlanner(self._org_only_settings, self._caps, self._policy,
                                   self._chat, self._audit)
        plan = await planner.plan(ctx, participants, include_chat=False,
                                  extra_audit={"kind": notice})
        targets = [r for r in plan.allowed if r.channel == DeliveryChannel.EMAIL
                   and r.address == ctx.organizer_email]
        if not targets:
            logger.info("organizer notice not sent: organizer not authorized",
                        extra={"kind": notice})
            return
        r = targets[0]
        reason = suppression_reason(self._s, self._caps, DeliveryChannel.EMAIL)
        async with self._uow() as uow:
            row = await uow.deliveries.get_or_create(None, instance_id, DeliveryChannel.EMAIL,
                                                     r.address, kind=notice)
            if DeliveryStatus(row.status) in FINAL_STATUSES:
                await uow.commit()
                return
            if reason is not None:
                await uow.deliveries.mark_suppressed(row.id, reason)
                await uow.commit()
                await self._record(AuditAction.DELIVERY_SUPPRESSED, instance_id, r.address,
                                   kind=notice, reason=reason)
                return
            prior = row.attempts or 0
            claimed = await uow.deliveries.claim_for_send(row.id)
            await uow.commit()
        if claimed is None:
            return
        attempts = max(claimed.attempts or 0, prior + 1)
        rendered = render_organizer_notice(notice, RecapContext(
            meeting_instance_id=instance_id, title=ctx.title, start=ctx.start, end=ctx.end,
            organizer_email=ctx.organizer_email, timezone=ctx.timezone))
        try:
            result = await self._email.send(EmailMessage(
                to=(r.address,), subject=rendered.subject, html_body=rendered.html_body,
                text_body=rendered.text_body, idempotency_key=claimed.idempotency_key))
        except OrcaError as exc:
            give_up = (not exc.retryable) or attempts >= self._max_attempts
            next_at = None if give_up else backoff_at(self._clock.now(), attempts, self._s,
                                                      exc.retry_after_seconds)
            async with self._uow() as uow:
                await uow.deliveries.mark_failed(claimed.id, exc.code, next_attempt_at=next_at)
                await uow.commit()
            if give_up:
                await self._record(AuditAction.DELIVERY_FAILED, instance_id, r.address,
                                   kind=notice, error=exc.code, attempts=attempts,
                                   abandoned=True)
                return
            raise DeliveryError(f"organizer notice failed: {exc.code}",
                                retry_after_seconds=exc.retry_after_seconds) from exc
        async with self._uow() as uow:
            await uow.deliveries.mark_sent(claimed.id, result.provider_message_id)
            await uow.commit()
        await self._record(AuditAction.DELIVERY_SENT, instance_id, r.address, kind=notice,
                           attempts=attempts)

    async def _record(self, action: AuditAction, instance_id: UUID, target: str,
                      **details: object) -> None:
        await self._audit.record(AuditRecord(
            action=action, actor=ACTOR, meeting_instance_id=instance_id, target=target,
            details={"channel": DeliveryChannel.EMAIL.value, **details}))
