from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import (
    ConfigurationError,
    CredentialsExpired,
    ModeViolation,
    RateLimited,
)
from app.database.models import MeetingInstance
from app.domain.enums import AttendeeResponse, OperatingMode
from app.domain.models import CalendarEvent
from app.integrations.factory import WorkspaceBundle, build_workspace
from app.integrations.google_calendar.client import GoogleCalendarClient
from app.integrations.google_common.errors import GooglePermissionDenied
from app.integrations.google_meet.events import parse_workspace_event
from app.integrations.google_meet.workspace_events import MEET_EVENT_TYPES
from app.integrations.mock_workspace import MockWorkspace

T0 = datetime(2026, 12, 15, 17, tzinfo=UTC)


class NoSecrets:
    async def get_secret(self, name: str) -> str:
        raise AssertionError("must not read secrets")

    async def set_secret(self, name: str, value: str) -> None:
        raise AssertionError("must not write secrets")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


@pytest.fixture
def ws(clock: FrozenClock) -> MockWorkspace:
    return MockWorkspace(clock=clock)


# ------------------------------------------------------------------ calendar sync semantics
async def test_sync_tokens_incremental_and_invalidation(ws: MockWorkspace) -> None:
    a = ws.add_event(start=T0 + timedelta(hours=2))
    full = await ws.sync(None)
    assert full.full_sync_performed
    assert [e.event_id for e in full.events] == [a.event_id]
    b = ws.add_event(start=T0 + timedelta(hours=3))
    ws.cancel_event(a.event_id)
    inc = await ws.sync(full.next_sync_token)
    assert not inc.full_sync_performed
    assert {e.event_id: e.status for e in inc.events} == {a.event_id: "cancelled",
                                                          b.event_id: "confirmed"}
    nothing = await ws.sync(inc.next_sync_token)
    assert nothing.events == ()
    ws.invalidate_sync_tokens()  # 410 GONE
    again = await ws.sync(inc.next_sync_token)
    assert again.full_sync_performed
    assert [e.event_id for e in again.events] == [b.event_id]  # cancelled hidden on full sync
    assert (await ws.sync(again.next_sync_token)).events == ()


async def test_update_event_reschedule_bumps_sequence(ws: MockWorkspace) -> None:
    ev = ws.add_event(start=T0)
    moved = ws.update_event(ev.event_id, start=T0 + timedelta(hours=1))
    assert moved.sequence == 1
    assert moved.end == T0 + timedelta(hours=1, minutes=30)


async def test_external_organizer_and_non_synthetic(ws: MockWorkspace) -> None:
    ev = ws.add_event(organizer="vendor@example.com", synthetic=False)
    assert ev.organizer_email == "vendor@example.com"
    assert not ev.is_synthetic


async def test_respond_updates_bot_only(ws: MockWorkspace) -> None:
    ev = ws.add_event(attendees=["jamie.chen@orcarehab.com", "partner@example.com"])
    await ws.respond(ev.event_id, AttendeeResponse.ACCEPTED)
    after = await ws.get_event(ev.event_id)
    assert after is not None
    assert after.bot_response == AttendeeResponse.ACCEPTED
    others = [a for a in after.attendees if not a.is_self]
    assert others == [a for a in ev.attendees if not a.is_self]
    assert ws.responses == [(ev.event_id, AttendeeResponse.ACCEPTED)]


# ------------------------------------------------------------------ failure injection
async def test_failure_injection(ws: MockWorkspace) -> None:
    ws.inject_rate_limit("meet.list_transcripts", times=2, retry_after=5)
    for _ in range(2):
        with pytest.raises(RateLimited) as exc:
            await ws.list_transcripts("conferenceRecords/x")
        assert exc.value.retry_after_seconds == 5
    assert await ws.list_transcripts("conferenceRecords/x") == []
    ws.deny_access("docs")
    with pytest.raises(GooglePermissionDenied):
        await ws.get_document_segments("anything")
    ws.allow_access("docs")
    ws.expire_credentials()
    with pytest.raises(CredentialsExpired):
        await ws.get_access_token()
    with pytest.raises(CredentialsExpired):
        await ws.sync(None)
    with pytest.raises(ValueError, match="unknown service"):
        ws.deny_access("gmail")


async def test_subscriptions_idempotent(ws: MockWorkspace, clock: FrozenClock) -> None:
    s1 = await ws.create_subscription("//meet.googleapis.com/spaces/A", MEET_EVENT_TYPES, "t")
    s2 = await ws.create_subscription("//meet.googleapis.com/spaces/A", MEET_EVENT_TYPES, "t")
    assert s1 == s2
    clock.advance(days=3)
    renewed = await ws.renew_subscription(s1.name)
    assert renewed.expire_time == clock.now() + timedelta(days=7)
    await ws.delete_subscription(s1.name)
    assert ws.subscriptions == {}


# ------------------------------------------------------------------ full synthetic workflow
async def test_full_synthetic_workflow_no_network(clock: FrozenClock) -> None:
    settings = Settings(mode=OperatingMode.MOCK)
    async with httpx.AsyncClient() as http:
        with respx.mock(assert_all_called=False) as router:
            bundle = build_workspace(settings, secrets=NoSecrets(), clock=clock, http=http)
            mock = bundle.mock
            assert mock is not None
            # 1. organizer invites the bot
            ev = mock.add_event(summary="Synthetic ops review", start=T0 + timedelta(hours=1))
            sync = await bundle.calendar.sync(None)
            invite = next(e for e in sync.events if e.event_id == ev.event_id)
            assert invite.bot_response == AttendeeResponse.NEEDS_ACTION
            # 2. accept + resolve space + subscribe
            await bundle.calendar.respond(ev.event_id, AttendeeResponse.ACCEPTED)
            space = await bundle.meet.resolve_space(invite.meeting_code or "")
            assert space is not None
            sub = await bundle.workspace_events.create_subscription(
                f"//meet.googleapis.com/{space}", MEET_EVENT_TYPES, settings.workspace_events_topic)
            # 3. meeting happens -> events published
            clock.advance(hours=1, minutes=1)
            rec = mock.start_conference(ev.event_id)
            started = parse_workspace_event(mock.published_events[-1])
            assert started.kind == "CONFERENCE_STARTED"
            assert started.conference_record_name == rec.name
            assert started.space_name == space
            src = mock.published_events[-1].source
            assert src == f"//workspaceevents.googleapis.com/{sub.name}"
            clock.advance(minutes=30)
            mock.end_conference(rec.name)
            mock.publish_transcript(rec.name, [("Alex Rivera", "Synthetic agenda review."),
                                               ("Jamie Chen", "Action: update the checklist.")])
            generated = parse_workspace_event(mock.published_events[-1])
            assert generated.kind == "TRANSCRIPT_FILE_GENERATED"
            # 4. transcript discovery + retrieval for THIS instance
            inst = MeetingInstance(id=uuid.uuid4(), calendar_event_id=ev.event_id,
                                   start_time=ev.start, end_time=ev.end,
                                   meeting_code=ev.meeting_code, meet_space_name=space)
            ref = await bundle.transcripts.find_transcript(inst)
            assert ref is not None
            assert ref.transcript_name == generated.transcript_name
            transcript = await bundle.transcripts.fetch(ref)
            assert [s.ref for s in transcript.segments] == ["T0001", "T0002"]
            assert transcript.segments[1].speaker == "Jamie Chen"
            assert await bundle.credentials.get_access_token() == "mock-access-token"
            assert len(router.calls) == 0  # zero HTTP


# ------------------------------------------------------------------ factory (real mode)
def _real_settings(mode: OperatingMode) -> Settings:
    extra = {"pilot_organizer_allowlist": ["alex.rivera@orcarehab.com"]} \
        if mode == OperatingMode.PILOT else {}
    return Settings(mode=mode,
                    google_oauth_secret_name="projects/orca-test/secrets/bot/versions/latest",
                    **extra)  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", [OperatingMode.READ_ONLY, OperatingMode.PREVIEW,
                                  OperatingMode.PILOT])
async def test_factory_real_mode_builds_real_clients(clock: FrozenClock,
                                                     mode: OperatingMode) -> None:
    async with httpx.AsyncClient() as http:
        bundle = build_workspace(_real_settings(mode), secrets=NoSecrets(), clock=clock,
                                 http=http)
    assert isinstance(bundle, WorkspaceBundle)
    assert bundle.mock is None
    assert isinstance(bundle.calendar, GoogleCalendarClient)


@pytest.mark.parametrize("mode", [OperatingMode.READ_ONLY, OperatingMode.PREVIEW])
async def test_factory_real_clients_refuse_mutations(clock: FrozenClock,
                                                     mode: OperatingMode) -> None:
    async with httpx.AsyncClient() as http:
        with respx.mock() as router:
            bundle = build_workspace(_real_settings(mode), secrets=NoSecrets(), clock=clock,
                                     http=http)
            with pytest.raises(ModeViolation):
                await bundle.calendar.respond("evt", AttendeeResponse.ACCEPTED)
            with pytest.raises(ModeViolation):
                await bundle.calendar.watch("c", "t", "https://x.example.com/w", 60)
            assert len(router.calls) == 0


async def test_factory_requires_real_secret_name(clock: FrozenClock) -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(ConfigurationError):
            build_workspace(Settings(mode=OperatingMode.READ_ONLY), secrets=NoSecrets(),
                            clock=clock, http=http)


def test_recurring_helper_ids(ws: MockWorkspace) -> None:
    occ = ws.add_recurring_event(first_start=T0, count=2, series_id="seriesA")
    assert [e.event_id for e in occ] == ["seriesA_20261215T170000Z", "seriesA_20261222T170000Z"]
    assert all(isinstance(e, CalendarEvent) and e.recurring_event_id == "seriesA" for e in occ)
    assert occ[0].meeting_code == occ[1].meeting_code
