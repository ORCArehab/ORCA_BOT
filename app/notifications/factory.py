"""Notifications factory called by the DI container (ARCHITECTURE §8)."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.domain.enums import OperatingMode
from app.domain.modes import Capabilities
from app.domain.ports import (
    AuditLogger,
    ChatSender,
    Clock,
    EmailSender,
    GoogleCredentialsProvider,
    MeetingPolicy,
    OrganizerNotifier,
    SummaryDistributor,
    UnitOfWorkFactory,
)
from app.integrations.gmail.sender import GmailSender
from app.integrations.google_chat.auth import AccessTokenSource, AdcChatAppCredentials
from app.integrations.google_chat.sender import (
    GoogleChatSender,
    MemberEmailResolver,
    NullMemberEmailResolver,
)
from app.notifications.distribution import SummaryDistributionService
from app.notifications.mock import MockChatSender, MockEmailSender
from app.notifications.organizer import OrganizerNoticeService


@dataclass(frozen=True)
class NotificationBundle:
    email: EmailSender
    chat: ChatSender
    distributor: SummaryDistributor
    organizer_notifier: OrganizerNotifier


def build_notifications(
    settings: Settings,
    *,
    google_credentials: GoogleCredentialsProvider,
    uow_factory: UnitOfWorkFactory,
    policy: MeetingPolicy,
    audit: AuditLogger,
    clock: Clock,
    http: httpx.AsyncClient,
    capabilities: Capabilities,
    chat_app_credentials: AccessTokenSource | None = None,
    member_email_resolver: MemberEmailResolver | None = None,
) -> NotificationBundle:
    """MOCK mode (or no real Google) => in-memory senders that never touch the network.

    Otherwise: Gmail as the bot user (``google_credentials``, scope gmail.send) and Google Chat
    as the Chat app (ADC service account, scope chat.bot). Real senders are constructed even in
    PREVIEW/READ_ONLY; the distributor's mode gates (external_delivery / delivery_enabled /
    dry_run) guarantee nothing is sent in those modes.
    """
    email: EmailSender
    chat: ChatSender
    if settings.mode == OperatingMode.MOCK or not capabilities.use_real_google:
        email = MockEmailSender(internal_domains=settings.all_internal_domains)
        chat = MockChatSender()
    else:
        email = GmailSender(
            http, google_credentials,
            sender_email=settings.bot_email, sender_name=settings.bot_display_name,
            internal_domains=settings.all_internal_domains,
            external_delivery=capabilities.external_delivery,
            delivery_enabled=settings.delivery_enabled,
        )
        chat = GoogleChatSender(
            http, chat_app_credentials or AdcChatAppCredentials(clock=clock),
            external_delivery=capabilities.external_delivery,
            delivery_enabled=settings.delivery_enabled,
            # Phase 1 (lead decision, least privilege): NO Admin SDK Directory lookup. Members
            # whose email is not in the Chat API response cannot be resolved => the space fails
            # closed. Opt-in: grant admin.directory.user.readonly to the bot (admin approval)
            # and pass DirectoryMemberEmailResolver(http, google_credentials) here.
            resolver=member_email_resolver or NullMemberEmailResolver(),
        )
    # Late-bind Chat membership lookup into the policy (A6 ``MeetingPolicy`` needs the members of
    # a space to authorize it; notifications are built after security, hence late binding).
    # Duck-typed so any policy without the hook keeps working (spaces then fail closed).
    attach = getattr(policy, "attach_space_member_resolver", None)
    if callable(attach):
        attach(chat.list_member_emails)
    distributor = SummaryDistributionService(
        settings, capabilities=capabilities, uow_factory=uow_factory, policy=policy,
        audit=audit, clock=clock, email=email, chat=chat,
    )
    notifier = OrganizerNoticeService(
        settings, capabilities=capabilities, uow_factory=uow_factory, policy=policy,
        audit=audit, clock=clock, email=email, chat=chat,
    )
    return NotificationBundle(email=email, chat=chat, distributor=distributor,
                              organizer_notifier=notifier)
