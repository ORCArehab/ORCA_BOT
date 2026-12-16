"""Recipient planning: candidates from TRUSTED data only, then layered authorization.

Layers (all must pass; every denial is audited as ``RECIPIENT_DENIED``):

1. Candidates come only from the calendar-derived meeting record (organizer; internal
   attendees if ``recipient_policy`` allows) and ``settings.chat_space_allowlist``.
   AI output (e.g. ``ActionItem.assignee_email``) is NEVER a source of recipients.
2. ``MeetingPolicy.authorize_recipients`` (Agent 6) — organizer-only default, never external,
   Chat spaces must be allowlisted.
3. Local defence in depth: internal domain check; Chat space in the settings allowlist.
   The PILOT recipient allowlist is NOT re-implemented here: per lead decision (finding F5)
   ``MeetingPolicy.authorize_recipients`` is the single authority for it (including its
   fallback to the organizer allowlist when the recipient allowlist is empty).
4. Chat spaces: sensitive meetings never go to Chat; every human member of the space must be an
   already-authorized individual recipient of this meeting (so a department-wide space is not
   used just because one participant is in it — pilot membership follows from that, since
   only policy-approved people count). Unverifiable membership => denied.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.core.config import Settings
from app.core.exceptions import OrcaError
from app.domain.enums import AttendeeResponse, AuditAction, DeliveryChannel, Sensitivity
from app.domain.models import AuditRecord, CalendarAttendee, MeetingContext, Recipient
from app.domain.modes import Capabilities
from app.domain.ports import AuditLogger, ChatSender, MeetingPolicy
from app.integrations.google_chat.sender import MembershipUnverifiable
from app.notifications.common import (
    ACTOR,
    ORGANIZER_AND_INTERNAL_ATTENDEES,
    domain_of,
    normalize_email,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RecipientPlan:
    allowed: list[Recipient] = field(default_factory=list)
    denied: list[tuple[Recipient, str]] = field(default_factory=list)
    # Chat spaces whose membership check failed transiently: retry later, do not deny.
    deferred: list[Recipient] = field(default_factory=list)

    @property
    def allowed_emails(self) -> frozenset[str]:
        return frozenset(r.address for r in self.allowed if r.channel == DeliveryChannel.EMAIL)


def build_candidates(settings: Settings, ctx: MeetingContext,
                     participants: Sequence[CalendarAttendee], *, include_chat: bool = True
                     ) -> list[Recipient]:
    out: list[Recipient] = []
    seen: set[tuple[DeliveryChannel, str]] = set()

    def add(channel: DeliveryChannel, address: str, name: str | None = None) -> None:
        key = (channel, address)
        if address and key not in seen:
            seen.add(key)
            out.append(Recipient(channel=channel, address=address, display_name=name))

    organizer = normalize_email(ctx.organizer_email)
    if organizer:
        add(DeliveryChannel.EMAIL, organizer)
    if settings.recipient_policy.strip().upper() == ORGANIZER_AND_INTERNAL_ATTENDEES:
        bot = normalize_email(settings.bot_email)
        for p in participants:
            email = normalize_email(p.email)
            if (not email or email == bot or p.is_self or p.resource
                    or p.response_status == AttendeeResponse.DECLINED):
                continue
            if domain_of(email) in settings.all_internal_domains:
                add(DeliveryChannel.EMAIL, email, p.display_name)
    if include_chat:
        for space in settings.chat_space_allowlist:
            add(DeliveryChannel.CHAT, space.strip())
    return out


class RecipientPlanner:
    def __init__(self, settings: Settings, capabilities: Capabilities, policy: MeetingPolicy,
                 chat: ChatSender, audit: AuditLogger) -> None:
        self._settings = settings
        self._caps = capabilities
        self._policy = policy
        self._chat = chat
        self._audit = audit

    async def _deny(self, plan: RecipientPlan, ctx: MeetingContext, r: Recipient, reason: str,
                    *, audit: bool, extra: dict[str, object] | None = None) -> None:
        plan.denied.append((r, reason))
        if audit:
            await self._audit.record(AuditRecord(
                action=AuditAction.RECIPIENT_DENIED, actor=ACTOR,
                meeting_instance_id=ctx.meeting_instance_id, target=r.address,
                details={"channel": r.channel.value, "reason": reason, **(extra or {})},
            ))

    async def plan(self, ctx: MeetingContext, participants: Sequence[CalendarAttendee], *,
                   audit: bool = True, include_chat: bool = True,
                   extra_audit: dict[str, object] | None = None) -> RecipientPlan:
        s = self._settings
        plan = RecipientPlan()
        candidates = build_candidates(s, ctx, participants, include_chat=include_chat)
        if not candidates:
            return plan
        decisions = await self._policy.authorize_recipients(ctx, candidates)
        decided = {(d.recipient.channel, d.recipient.address): d for d in decisions}
        allowlisted_spaces = {x.strip() for x in s.chat_space_allowlist}

        policy_ok: list[Recipient] = []
        for r in candidates:
            d = decided.get((r.channel, r.address))
            if d is None:  # policy did not rule on it => deny (fail closed)
                await self._deny(plan, ctx, r, "no policy decision", audit=audit,
                                 extra=extra_audit)
                continue
            if not d.allowed:
                await self._deny(plan, ctx, r, f"policy: {d.reason}", audit=audit,
                                 extra=extra_audit)
                continue
            if r.channel == DeliveryChannel.EMAIL:
                if domain_of(r.address) not in s.all_internal_domains:
                    await self._deny(plan, ctx, r, "external recipient", audit=audit,
                                     extra=extra_audit)
                    continue
            elif r.address not in allowlisted_spaces:
                await self._deny(plan, ctx, r, "chat space not allowlisted", audit=audit,
                                 extra=extra_audit)
                continue
            policy_ok.append(r)

        plan.allowed = [r for r in policy_ok if r.channel == DeliveryChannel.EMAIL]
        authorized_people = plan.allowed_emails | {normalize_email(s.bot_email)}
        for r in (x for x in policy_ok if x.channel == DeliveryChannel.CHAT):
            if ctx.sensitivity != Sensitivity.STANDARD:
                await self._deny(plan, ctx, r, f"{ctx.sensitivity.value} meeting: chat delivery "
                                 "disabled", audit=audit, extra=extra_audit)
                continue
            try:
                members = await self._chat.list_member_emails(r.address)
            except MembershipUnverifiable as exc:
                await self._deny(plan, ctx, r, f"membership unverifiable: {exc.message}",
                                 audit=audit, extra=extra_audit)
                continue
            except OrcaError as exc:
                if exc.retryable:
                    logger.warning("chat membership check deferred",
                                   extra={"space": r.address, "error": exc.code})
                    plan.deferred.append(r)
                    continue
                await self._deny(plan, ctx, r, f"membership check failed: {exc.code}",
                                 audit=audit, extra=extra_audit)
                continue
            humans = {normalize_email(m) for m in members}
            if not humans:
                await self._deny(plan, ctx, r, "space has no verifiable human members",
                                 audit=audit, extra=extra_audit)
                continue
            unauthorized = humans - authorized_people
            if unauthorized:
                await self._deny(plan, ctx, r,
                                 f"{len(unauthorized)} space member(s) not authorized for "
                                 "this meeting", audit=audit, extra=extra_audit)
                continue
            plan.allowed.append(r)
        return plan
