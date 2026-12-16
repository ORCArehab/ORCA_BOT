"""Render a summary's email + Chat output WITHOUT sending anything (review API / PREVIEW mode).

No sender is called, no delivery rows are created and no audit records are written (the
caller — the review API — audits ``SUMMARY_VIEWED`` itself). Recipient planning uses the same
policy as distribution but in non-auditing mode, so reviewers see who *would* receive it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from app.core.config import Settings
from app.domain.enums import MeetingPermission
from app.domain.models import Principal
from app.domain.modes import Capabilities
from app.domain.ports import AuditLogger, ChatSender, MeetingPolicy, UnitOfWorkFactory
from app.notifications.common import (
    DEFAULT_TIMEZONE,
    recap_url,
    safe_transcript_url,
    suppression_reason,
)
from app.notifications.distribution import distributable_statuses, load_summary
from app.notifications.recipients import RecipientPlanner
from app.notifications.rendering import (
    RecapContext,
    RenderedChat,
    RenderedEmail,
    render_recap_chat,
    render_recap_email,
)


@dataclass(frozen=True, slots=True)
class PlannedRecipient:
    channel: str
    address: str
    allowed: bool
    reason: str | None  # denial reason, or suppression reason for allowed recipients


@dataclass(frozen=True, slots=True)
class NotificationPreview:
    summary_id: UUID
    summary_status: str
    distributable: bool
    email: RenderedEmail
    chat: RenderedChat
    recipients: tuple[PlannedRecipient, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "summary_id": str(self.summary_id),
            "summary_status": self.summary_status,
            "distributable": self.distributable,
            "email": {"subject": self.email.subject, "html_body": self.email.html_body,
                      "text_body": self.email.text_body},
            "chat": {"text": self.chat.text, "cards_v2": list(self.chat.cards_v2)},
            "recipients": [
                {"channel": r.channel, "address": r.address, "allowed": r.allowed,
                 "reason": r.reason} for r in self.recipients
            ],
        }


class _NoAudit:
    async def record(self, record: object) -> None:
        return None


class NotificationPreviewer:
    def __init__(self, settings: Settings, *, capabilities: Capabilities,
                 uow_factory: UnitOfWorkFactory, policy: MeetingPolicy, chat: ChatSender,
                 timezone: str = DEFAULT_TIMEZONE) -> None:
        self._s = settings
        self._caps = capabilities
        self._uow = uow_factory
        self._policy = policy
        self._chat = chat
        self._tz = timezone

    async def preview(self, summary_id: UUID, *, viewer_email: str | None = None,
                      plan_recipients: bool = True) -> NotificationPreview:
        """``viewer_email``: render the transcript link as that person would see it (only if
        they may view the transcript). ``None`` => no transcript link."""
        loaded = await load_summary(self._uow, summary_id, timezone=self._tz)
        ctx = loaded.context
        base = RecapContext(
            meeting_instance_id=ctx.meeting_instance_id, title=ctx.title, start=ctx.start,
            end=ctx.end, organizer_email=ctx.organizer_email, attendees=ctx.attendees,
            timezone=ctx.timezone, recap_url=recap_url(self._s, ctx.meeting_instance_id),
        )
        link: str | None = None
        url = safe_transcript_url(loaded.transcript_ref.export_uri if loaded.transcript_ref
                                  else None)
        if url and viewer_email:
            d = await self._policy.check_meeting_access(
                Principal(email=viewer_email), loaded.instance, loaded.participants,
                MeetingPermission.VIEW_TRANSCRIPT)
            link = url if d.allowed else None
        email = render_recap_email(loaded.analysis, replace(base, transcript_url=link))
        chat = render_recap_chat(loaded.analysis, base, card_id=f"recap-{summary_id}")

        planned: list[PlannedRecipient] = []
        if plan_recipients:
            audit: AuditLogger = _NoAudit()
            planner = RecipientPlanner(self._s, self._caps, self._policy, self._chat, audit)
            plan = await planner.plan(ctx, loaded.participants, audit=False)
            for r in plan.allowed:
                planned.append(PlannedRecipient(r.channel.value, r.address, True,
                                                suppression_reason(self._s, self._caps,
                                                                   r.channel)))
            for r, reason in plan.denied:
                planned.append(PlannedRecipient(r.channel.value, r.address, False, reason))
            for r in plan.deferred:
                planned.append(PlannedRecipient(r.channel.value, r.address, False,
                                                "membership check temporarily unavailable"))
        status = str(getattr(loaded.summary.status, "value", loaded.summary.status))
        return NotificationPreview(
            summary_id=summary_id, summary_status=status,
            distributable=loaded.summary.status in distributable_statuses(self._s, self._caps),
            email=email, chat=chat, recipients=tuple(planned),
        )


__all__ = ["NotificationPreview", "NotificationPreviewer",
           "PlannedRecipient"]
