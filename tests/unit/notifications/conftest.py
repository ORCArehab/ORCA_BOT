from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from notif_fakes import (
    ORGANIZER,
    SPACE_DEPT,
    SPACE_NOT_ALLOWLISTED,
    SPACE_OK,
    Builder,
    FakeAudit,
    FakePolicy,
    FakeStore,
    FakeUoWFactory,
    make_settings,
)

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.domain.modes import capabilities_for
from app.notifications.distribution import SummaryDistributionService
from app.notifications.mock import MockChatSender, MockEmailSender
from app.notifications.organizer import OrganizerNoticeService


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(datetime(2026, 12, 16, 20, 0, tzinfo=UTC))


@pytest.fixture
def store(clock: FrozenClock) -> FakeStore:
    return FakeStore(clock)


@pytest.fixture
def uow_factory(store: FakeStore) -> FakeUoWFactory:
    return FakeUoWFactory(store)


@pytest.fixture
def policy() -> FakePolicy:
    return FakePolicy(allowlisted_spaces=[SPACE_OK, SPACE_DEPT, SPACE_NOT_ALLOWLISTED])


@pytest.fixture
def audit() -> FakeAudit:
    return FakeAudit()


@pytest.fixture
def email() -> MockEmailSender:
    return MockEmailSender(internal_domains={"orcarehab.com"})


@pytest.fixture
def chat() -> MockChatSender:
    c = MockChatSender()
    c.space_members[SPACE_OK] = {ORGANIZER}
    c.space_members[SPACE_DEPT] = {ORGANIZER, "dept.member1@orcarehab.com",
                                   "dept.member2@orcarehab.com"}
    return c


@pytest.fixture
def build_distributor(uow_factory: FakeUoWFactory, policy: FakePolicy, audit: FakeAudit,
                      clock: FrozenClock, email: MockEmailSender, chat: MockChatSender
                      ) -> Builder:
    def _build(settings: Settings | None = None, **kw: Any) -> SummaryDistributionService:
        s = settings or make_settings(**kw)
        return SummaryDistributionService(
            s, capabilities=capabilities_for(s.mode), uow_factory=uow_factory, policy=policy,
            audit=audit, clock=clock, email=email, chat=chat,
        )
    return _build


@pytest.fixture
def build_notifier(uow_factory: FakeUoWFactory, policy: FakePolicy, audit: FakeAudit,
                   clock: FrozenClock, email: MockEmailSender, chat: MockChatSender
                   ) -> Callable[..., OrganizerNoticeService]:
    def _build(settings: Settings | None = None, **kw: Any) -> OrganizerNoticeService:
        s = settings or make_settings(**kw)
        return OrganizerNoticeService(
            s, capabilities=capabilities_for(s.mode), uow_factory=uow_factory, policy=policy,
            audit=audit, clock=clock, email=email, chat=chat,
        )
    return _build


@pytest.fixture
async def http() -> httpx.AsyncClient:
    async with httpx.AsyncClient() as client:
        yield client  # type: ignore[misc]


@pytest.fixture
def router() -> respx.MockRouter:
    """Every request must match a mocked route — unmocked hosts fail (no network)."""
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as r:
        yield r  # type: ignore[misc]
