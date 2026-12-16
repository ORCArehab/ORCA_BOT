"""Organizer notices, preview rendering and the notifications factory."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from notif_fakes import (
    ATTENDEE,
    DOCS_URL,
    ORGANIZER,
    SPACE_DEPT,
    SPACE_OK,
    FakeAudit,
    FakePolicy,
    FakeStore,
    FakeUoWFactory,
    make_settings,
    seed_meeting,
)

from app.core.clock import FrozenClock
from app.core.exceptions import DeliveryError, PermanentDeliveryError
from app.domain.enums import AuditAction, DeliveryStatus, OperatingMode, SummaryStatus
from app.domain.modes import capabilities_for
from app.integrations.gmail.sender import GmailSender
from app.integrations.google_chat.sender import GoogleChatSender
from app.notifications.factory import NotificationBundle, build_notifications
from app.notifications.mock import MockChatSender, MockEmailSender
from app.notifications.organizer import OrganizerNoticeService
from app.notifications.preview import NotificationPreviewer

NotifierBuilder = Callable[..., OrganizerNoticeService]


# ----------------------------------------------------------------------- organizer notices
async def test_no_transcript_notice_sent_once_to_organizer_only(
        build_notifier: NotifierBuilder, store: FakeStore, email: MockEmailSender,
        chat: MockChatSender, audit: FakeAudit) -> None:
    inst, _ = seed_meeting(store)
    svc = build_notifier(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES")
    await svc.notify_organizer(inst, "NO_TRANSCRIPT")
    await svc.notify_organizer(inst, "NO_TRANSCRIPT")
    assert [m.to for m in email.sent] == [(ORGANIZER,)]
    assert chat.posted == []
    m = email.sent[0]
    assert m.subject.startswith("ORCA AI | No transcript available — Weekly Clinic Ops Sync")
    assert "Transcription must be turned on" in m.text_body
    row = next(iter(store.deliveries.values()))
    assert row.kind == "NO_TRANSCRIPT"
    assert row.summary_id is None
    assert len(audit.actions(AuditAction.DELIVERY_SENT)) == 1


async def test_different_notice_kinds_are_distinct(build_notifier: NotifierBuilder,
                                                   store: FakeStore,
                                                   email: MockEmailSender) -> None:
    inst, _ = seed_meeting(store)
    svc = build_notifier()
    await svc.notify_organizer(inst, "TRANSCRIPT_ACCESS_DENIED")
    await svc.notify_organizer(inst, "PROCESSING_FAILED")
    assert len(email.sent) == 2


async def test_notice_unknown_kind(build_notifier: NotifierBuilder, store: FakeStore) -> None:
    inst, _ = seed_meeting(store)
    with pytest.raises(ValueError, match="unknown organizer notice"):
        await build_notifier().notify_organizer(inst, "HELLO")


@pytest.mark.parametrize("kw", [{"delivery_enabled": False}, {"dry_run": True},
                                {"mode": OperatingMode.PREVIEW}, {"email_enabled": False}])
async def test_notice_mode_gates(build_notifier: NotifierBuilder, store: FakeStore,
                                 email: MockEmailSender, kw: dict[str, object]) -> None:
    inst, _ = seed_meeting(store)
    await build_notifier(**kw).notify_organizer(inst, "NO_TRANSCRIPT")
    assert email.sent == []
    assert next(iter(store.deliveries.values())).status == DeliveryStatus.SUPPRESSED


async def test_notice_policy_denied_organizer(build_notifier: NotifierBuilder, store: FakeStore,
                                              email: MockEmailSender, policy: FakePolicy,
                                              audit: FakeAudit) -> None:
    policy.deny.add(ORGANIZER)
    inst, _ = seed_meeting(store)
    await build_notifier().notify_organizer(inst, "NO_TRANSCRIPT")
    assert email.sent == []
    assert store.deliveries == {}
    assert audit.actions(AuditAction.RECIPIENT_DENIED)[0].details["kind"] == "NO_TRANSCRIPT"


async def test_notice_retry_then_abandon(build_notifier: NotifierBuilder, store: FakeStore,
                                         email: MockEmailSender, clock: FrozenClock,
                                         audit: FakeAudit) -> None:
    inst, _ = seed_meeting(store)
    email.fail_always(DeliveryError("503"))
    svc = build_notifier(job_max_attempts=2)
    with pytest.raises(DeliveryError):
        await svc.notify_organizer(inst, "NO_TRANSCRIPT")
    clock.advance(hours=1)
    await svc.notify_organizer(inst, "NO_TRANSCRIPT")  # 2nd attempt: abandoned, no raise
    assert next(iter(store.deliveries.values())).status == DeliveryStatus.ABANDONED
    assert len(audit.actions(AuditAction.DELIVERY_FAILED)) == 1


async def test_notice_permanent_error_abandons(build_notifier: NotifierBuilder,
                                               store: FakeStore,
                                               email: MockEmailSender) -> None:
    inst, _ = seed_meeting(store)
    email.fail_next(PermanentDeliveryError("400"))
    await build_notifier().notify_organizer(inst, "PROCESSING_FAILED")
    assert next(iter(store.deliveries.values())).status == DeliveryStatus.ABANDONED


# --------------------------------------------------------------------------------- preview
def previewer(uow_factory: FakeUoWFactory, policy: FakePolicy, chat: MockChatSender,
              **kw: object) -> NotificationPreviewer:
    s = make_settings(**kw)
    return NotificationPreviewer(s, capabilities=capabilities_for(s.mode),
                                 uow_factory=uow_factory, policy=policy, chat=chat)


async def test_preview_renders_without_sending(uow_factory: FakeUoWFactory, store: FakeStore,
                                               policy: FakePolicy, chat: MockChatSender,
                                               email: MockEmailSender) -> None:
    _, sid = seed_meeting(store, status=SummaryStatus.PENDING_REVIEW)
    p = await previewer(uow_factory, policy, chat, mode=OperatingMode.PREVIEW).preview(sid)
    assert p.email.subject == "ORCA AI | Meeting Recap — Weekly Clinic Ops Sync — Dec 16, 2026"
    assert DOCS_URL not in p.email.html_body  # no viewer => no transcript link
    assert p.distributable is False
    assert p.summary_status == "PENDING_REVIEW"
    assert email.sent == []
    assert chat.posted == []
    assert store.deliveries == {}
    recips = {(r.channel, r.address): r for r in p.recipients}
    assert recips[("EMAIL", ORGANIZER)].allowed
    assert "external delivery" in (recips[("EMAIL", ORGANIZER)].reason or "")
    assert recips[("CHAT", SPACE_OK)].allowed
    assert not recips[("CHAT", SPACE_DEPT)].allowed
    d = p.as_dict()
    assert d["chat"]["cards_v2"]
    assert d["email"]["text_body"]


async def test_preview_transcript_link_for_authorized_viewer(
        uow_factory: FakeUoWFactory, store: FakeStore, policy: FakePolicy,
        chat: MockChatSender) -> None:
    _, sid = seed_meeting(store)
    pv = previewer(uow_factory, policy, chat)
    assert DOCS_URL in (await pv.preview(sid, viewer_email=ORGANIZER)).email.html_body
    assert DOCS_URL not in (await pv.preview(sid, viewer_email=ATTENDEE)).email.html_body


# --------------------------------------------------------------------------------- factory
class _Creds:
    async def get_access_token(self) -> str:
        return "t"


def _bundle(settings_kw: dict[str, object], uow_factory: FakeUoWFactory, policy: FakePolicy,
            audit: FakeAudit, clock: FrozenClock, http: httpx.AsyncClient) -> NotificationBundle:
    s = make_settings(**settings_kw)
    return build_notifications(s, google_credentials=_Creds(), uow_factory=uow_factory,
                               policy=policy, audit=audit, clock=clock, http=http,
                               capabilities=capabilities_for(s.mode),
                               chat_app_credentials=_Creds())


async def test_factory_mock_mode_uses_mocks(uow_factory: FakeUoWFactory, policy: FakePolicy,
                                            audit: FakeAudit, clock: FrozenClock,
                                            http: httpx.AsyncClient) -> None:
    b = _bundle({"mode": OperatingMode.MOCK}, uow_factory, policy, audit, clock, http)
    assert isinstance(b.email, MockEmailSender)
    assert isinstance(b.chat, MockChatSender)
    assert hasattr(b.distributor, "distribute")
    assert hasattr(b.organizer_notifier,
                                                            "notify_organizer")


async def test_factory_real_mode_uses_real_adapters(uow_factory: FakeUoWFactory,
                                                    policy: FakePolicy, audit: FakeAudit,
                                                    clock: FrozenClock,
                                                    http: httpx.AsyncClient) -> None:
    b = _bundle({"mode": OperatingMode.PILOT}, uow_factory, policy, audit, clock, http)
    assert isinstance(b.email, GmailSender)
    assert isinstance(b.chat, GoogleChatSender)


async def test_factory_preview_mode_real_adapters_but_nothing_sent(
        uow_factory: FakeUoWFactory, store: FakeStore, policy: FakePolicy, audit: FakeAudit,
        clock: FrozenClock, http: httpx.AsyncClient, router: object) -> None:
    """PREVIEW: real adapter objects, but the gate suppresses before any HTTP call
    (``router`` asserts every request is mocked; none are registered => any call fails)."""
    b = _bundle({"mode": OperatingMode.PREVIEW, "delivery_enabled": True,
                 "chat_space_allowlist": []}, uow_factory, policy, audit, clock, http)
    _, sid = seed_meeting(store)
    assert await b.distributor.distribute(sid) is True
    assert {d.status for d in store.deliveries.values()} == {DeliveryStatus.SUPPRESSED}


async def test_factory_phase1_uses_null_member_resolver(uow_factory: FakeUoWFactory,
                                                       policy: FakePolicy, audit: FakeAudit,
                                                       clock: FrozenClock,
                                                       http: httpx.AsyncClient) -> None:
    from app.integrations.google_chat.sender import NullMemberEmailResolver

    b = _bundle({"mode": OperatingMode.PILOT}, uow_factory, policy, audit, clock, http)
    assert isinstance(b.chat._resolver, NullMemberEmailResolver)


async def test_factory_real_adapters_refuse_when_delivery_disabled(
        uow_factory: FakeUoWFactory, policy: FakePolicy, audit: FakeAudit, clock: FrozenClock,
        http: httpx.AsyncClient, router: object) -> None:
    from app.core.exceptions import ModeViolation
    from app.domain.models import ChatMessage, EmailMessage

    b = _bundle({"mode": OperatingMode.PILOT, "delivery_enabled": False}, uow_factory, policy,
                audit, clock, http)
    with pytest.raises(ModeViolation):
        await b.email.send(EmailMessage(to=(ORGANIZER,), subject="s", html_body="h",
                                        text_body="t", idempotency_key="k"))
    with pytest.raises(ModeViolation):
        await b.chat.post(ChatMessage(space=SPACE_OK, text="t", request_id="r"))
