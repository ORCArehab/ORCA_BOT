"""Compatibility check: notifications factory + distributor with Agent 6's real
``DefaultMeetingPolicy`` (skipped if that module is unavailable). In-memory senders only."""

from __future__ import annotations

import httpx
import pytest
from notif_fakes import (
    ATTENDEE,
    ORGANIZER,
    SPACE_DEPT,
    SPACE_OK,
    FakeAudit,
    FakeStore,
    FakeUoWFactory,
    make_settings,
    seed_meeting,
)

from app.core.clock import FrozenClock
from app.domain.enums import AuditAction, OperatingMode, Sensitivity
from app.domain.modes import capabilities_for
from app.notifications.factory import build_notifications
from app.notifications.mock import MockChatSender, MockEmailSender

policy_mod = pytest.importorskip("app.permissions.policy")
directory_mod = pytest.importorskip("app.permissions.directory")


class _Creds:
    async def get_access_token(self) -> str:
        return "t"


async def _setup(store: FakeStore, clock: FrozenClock, http: httpx.AsyncClient,
                 **settings_kw: object) -> tuple[object, MockEmailSender, MockChatSender,
                                                 FakeAudit]:
    # MOCK-mode senders, but a delivery-capable gate is needed to observe sends: build the
    # bundle in MOCK mode, then construct the distributor with PRODUCTION capabilities.
    s = make_settings(**settings_kw)
    policy = policy_mod.DefaultMeetingPolicy(s, directory_mod.MockDirectory())
    audit = FakeAudit()
    mock_s = make_settings(mode=OperatingMode.MOCK)
    bundle = build_notifications(mock_s, google_credentials=_Creds(),
                                 uow_factory=FakeUoWFactory(store), policy=policy, audit=audit,
                                 clock=clock, http=http, capabilities=capabilities_for(s.mode))
    assert isinstance(bundle.email, MockEmailSender)
    assert isinstance(bundle.chat, MockChatSender)
    from app.notifications.distribution import SummaryDistributionService

    dist = SummaryDistributionService(s, capabilities=capabilities_for(s.mode),
                                      uow_factory=FakeUoWFactory(store), policy=policy,
                                      audit=audit, clock=clock, email=bundle.email,
                                      chat=bundle.chat)
    return dist, bundle.email, bundle.chat, audit


async def test_real_policy_organizer_only_and_space_membership(
        store: FakeStore, clock: FrozenClock, http: httpx.AsyncClient) -> None:
    dist, email, chat, audit = await _setup(store, clock, http)
    chat.space_members[SPACE_OK] = {ORGANIZER}
    chat.space_members[SPACE_DEPT] = {ORGANIZER, "dept.member1@orcarehab.com"}
    _, sid = seed_meeting(store)
    assert await dist.distribute(sid)  # type: ignore[attr-defined]
    assert [m.to for m in email.sent] == [(ORGANIZER,)]
    assert [m.space for m in chat.posted] == [SPACE_OK]  # resolver was attached by factory
    denied = {r.target for r in audit.actions(AuditAction.RECIPIENT_DENIED)}
    assert SPACE_DEPT in denied


async def test_real_policy_internal_attendees_and_sensitive(
        store: FakeStore, clock: FrozenClock, http: httpx.AsyncClient) -> None:
    dist, email, chat, _ = await _setup(
        store, clock, http, recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES")
    chat.space_members[SPACE_OK] = {ORGANIZER}
    chat.space_members[SPACE_DEPT] = {ORGANIZER}
    _, sid = seed_meeting(store)
    await dist.distribute(sid)  # type: ignore[attr-defined]
    assert sorted(m.to[0] for m in email.sent) == sorted([ORGANIZER, ATTENDEE])
    _, sid_hr = seed_meeting(store, sensitivity=Sensitivity.HR)
    email.sent.clear()
    chat.posted.clear()
    await dist.distribute(sid_hr)  # type: ignore[attr-defined]
    assert [m.to for m in email.sent] == [(ORGANIZER,)]  # HR: organizer only
    assert chat.posted == []


async def test_real_policy_pilot_allowlist_fallback(
        store: FakeStore, clock: FrozenClock, http: httpx.AsyncClient) -> None:
    """PILOT: empty recipient allowlist => A6 falls back to the organizer allowlist."""
    dist, email, _, _ = await _setup(store, clock, http, mode=OperatingMode.PILOT,
                                     pilot_recipient_allowlist=[], chat_space_allowlist=[])
    _, sid = seed_meeting(store)
    await dist.distribute(sid)  # type: ignore[attr-defined]
    assert [m.to for m in email.sent] == [(ORGANIZER,)]
    dist2, email2, _, audit2 = await _setup(
        store, clock, http, mode=OperatingMode.PILOT,
        pilot_recipient_allowlist=["someone.else@orcarehab.com"], chat_space_allowlist=[])
    _, sid2 = seed_meeting(store)
    await dist2.distribute(sid2)  # type: ignore[attr-defined]
    assert email2.sent == []
    assert ORGANIZER in {r.target for r in audit2.actions(AuditAction.RECIPIENT_DENIED)}
