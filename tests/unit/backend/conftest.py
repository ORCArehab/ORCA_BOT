from __future__ import annotations

import random
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.container import Container, build_container
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.domain.enums import AttendeeResponse, JobType
from app.domain.models import CalendarAttendee, CalendarEvent
from app.meetings.registry import default_registry
from app.workers.dispatchers import InlineDispatcher
from app.workers.runner import JobRunner
from tests.unit.backend.fakes import (
    Dummy,
    FakeAnalyzer,
    FakeAuditLogger,
    FakeCalendar,
    FakeDistributor,
    FakeMeet,
    FakeNotifier,
    FakePolicy,
    FakeSecrets,
    FakeStore,
    FakeTranscripts,
    FakeUoWFactory,
    FakeVerifier,
    FakeWorkspaceEvents,
    PassthroughRedactor,
)

T0 = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)
ORGANIZER = "alex.rivera@orcarehab.com"
ATTENDEE = "sam.lee@orcarehab.com"
OUTSIDER = "jordan.kim@orcarehab.com"
BOT = "orcabot@orcarehab.com"


def make_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"environment": "test", "mode": "MOCK", "log_json": False,
                            "job_max_attempts": 3, "job_backoff_base_seconds": 30}
    base.update(kw)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def make_event(event_id: str = "evt1", *, start: datetime | None = None,
               duration: timedelta = timedelta(hours=1), organizer: str = ORGANIZER,
               bot_response: AttendeeResponse | None = AttendeeResponse.NEEDS_ACTION,
               status: str = "confirmed", code: str | None = "abc-mnop-xyz",
               sequence: int = 0, updated: datetime | None = None,
               recurring_event_id: str | None = None) -> CalendarEvent:
    start = start or T0 + timedelta(hours=2)
    attendees = [
        CalendarAttendee(email=organizer, organizer=True,
                         response_status=AttendeeResponse.ACCEPTED),
        CalendarAttendee(email=ATTENDEE),
    ]
    if bot_response is not None:
        attendees.append(CalendarAttendee(email=BOT, is_self=True, response_status=bot_response))
    return CalendarEvent(
        event_id=event_id, ical_uid=f"{recurring_event_id or event_id}@google.com",
        recurring_event_id=recurring_event_id, status=status,
        summary="Synthetic pilot sync", organizer_email=organizer, start=start,
        end=start + duration, attendees=tuple(attendees), meeting_code=code,
        meet_uri=f"https://meet.google.com/{code}" if code else None,
        updated=updated or T0, sequence=sequence, is_synthetic=True,
    )


@dataclass
class Env:
    settings: Settings
    clock: FrozenClock
    store: FakeStore
    container: Container
    calendar: FakeCalendar
    meet: FakeMeet
    events: FakeWorkspaceEvents
    transcripts: FakeTranscripts
    analyzer: FakeAnalyzer
    distributor: FakeDistributor
    notifier: FakeNotifier
    audit_logger: FakeAuditLogger
    verifier: FakeVerifier
    dispatcher: InlineDispatcher

    async def enqueue(self, job_type: JobType, key: str, **kw: Any) -> Any:
        async with self.container.uow_factory() as uow:
            job, _ = await uow.jobs.enqueue(job_type, key, **kw)
            await uow.commit()
        return job

    async def drain(self, n: int = 100) -> int:
        return await self.container.run_due_jobs(max_iterations=n)


EnvFactory = Callable[..., Env]


@pytest.fixture
async def env_factory() -> AsyncIterator[EnvFactory]:
    clients: list[httpx.AsyncClient] = []

    def factory(**settings_kw: Any) -> Env:
        settings = make_settings(**settings_kw)
        clock = FrozenClock(T0)
        store = FakeStore(clock=clock)
        http = httpx.AsyncClient()
        clients.append(http)
        parts = {
            "calendar": FakeCalendar(), "meet": FakeMeet(),
            "events": FakeWorkspaceEvents(clock), "transcripts": FakeTranscripts(),
            "analyzer": FakeAnalyzer(), "distributor": FakeDistributor(),
            "notifier": FakeNotifier(), "audit_logger": FakeAuditLogger(),
            "verifier": FakeVerifier(), "dispatcher": InlineDispatcher(),
        }
        parts["meet"].spaces["abc-mnop-xyz"] = "spaces/SPACE1"
        container = build_container(
            settings, clock=clock, uow_factory=FakeUoWFactory(store), engine=None, http=http,
            secrets=FakeSecrets(), directory=Dummy(), policy=FakePolicy(),
            audit=parts["audit_logger"], redactor=PassthroughRedactor(),
            request_verifier=parts["verifier"], google_credentials=Dummy(),
            calendar=parts["calendar"], meet=parts["meet"], docs=Dummy(),
            workspace_events=parts["events"], transcripts=parts["transcripts"],
            mock_workspace=None, analyzer=parts["analyzer"], email=Dummy(), chat=Dummy(),
            distributor=parts["distributor"], organizer_notifier=parts["notifier"],
            dispatcher=parts["dispatcher"], worker_id="test-worker",
        )
        container.set_runner(JobRunner(container, default_registry(), worker_id="test-worker",
                                       rng=random.Random(7)))
        return Env(settings=settings, clock=clock, store=store, container=container, **parts)

    yield factory
    for c in clients:
        await c.aclose()


@pytest.fixture
def env(env_factory: EnvFactory) -> Env:
    return env_factory()
