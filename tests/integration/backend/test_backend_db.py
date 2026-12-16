"""A1 orchestration against the real A3 database layer (PostgreSQL ``orca_test_a1``).

Google/AI/notification ports are in-memory fakes; the UnitOfWork, repositories, job claim
(lease), optimistic locking and uniqueness constraints are real. Skips cleanly when the
database or A3's layer is unavailable.
"""

from __future__ import annotations

import os
import random
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.integration

A1_URL = os.environ.get("ORCA_A1_TEST_DATABASE_URL",
                        "postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a1")


def _migrate(url: str) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    sync = make_url(url).set(drivername="postgresql+psycopg2").render_as_string(
        hide_password=False)
    engine = create_engine(sync)
    try:
        with engine.connect() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS orca_ai CASCADE"))
            conn.commit()
            cfg = Config(os.path.join(root, "alembic.ini"))
            cfg.set_main_option("script_location", os.path.join(root, "migrations"))
            cfg.attributes["connection"] = conn
            cfg.attributes["schema"] = "orca_ai"
            command.upgrade(cfg, "head")
            conn.commit()
    finally:
        engine.dispose()


@pytest.fixture
async def db_env() -> AsyncIterator[Any]:
    try:
        from app.database.session import create_uow_factory

        _migrate(A1_URL)
    except Exception as exc:  # DB down / A3 layer missing → skip cleanly
        pytest.skip(f"database layer unavailable: {type(exc).__name__}")

    from app.container import build_container
    from app.meetings.registry import default_registry
    from app.workers.runner import JobRunner
    from tests.unit.backend import conftest as uc
    from tests.unit.backend import fakes as f

    settings = uc.make_settings(database_url=A1_URL)
    clock = uc.FrozenClock(uc.T0)
    engine, uow_factory = create_uow_factory(settings, clock=clock)
    http = httpx.AsyncClient()
    parts = {"calendar": f.FakeCalendar(), "meet": f.FakeMeet(),
             "events": f.FakeWorkspaceEvents(clock), "transcripts": f.FakeTranscripts(),
             "analyzer": f.FakeAnalyzer(), "distributor": f.FakeDistributor(),
             "notifier": f.FakeNotifier()}
    parts["meet"].spaces["abc-mnop-xyz"] = "spaces/SPACE1"
    container = build_container(
        settings, clock=clock, uow_factory=uow_factory, engine=engine, http=http,
        secrets=f.FakeSecrets(), directory=f.Dummy(), policy=f.FakePolicy(),
        audit=f.FakeAuditLogger(), redactor=f.PassthroughRedactor(),
        request_verifier=f.FakeVerifier(), google_credentials=f.Dummy(),
        calendar=parts["calendar"], meet=parts["meet"], docs=f.Dummy(),
        workspace_events=parts["events"], transcripts=parts["transcripts"],
        mock_workspace=None, analyzer=parts["analyzer"], email=f.Dummy(), chat=f.Dummy(),
        distributor=parts["distributor"], organizer_notifier=parts["notifier"],
        worker_id="it-worker",
    )
    container.set_runner(JobRunner(container, default_registry(), worker_id="it-worker",
                                   rng=random.Random(1)))
    yield container, clock, parts
    await container.aclose()


async def _state(container: Any, event_id: str = "evt1") -> Any:
    async with container.uow_factory() as uow:
        inst = await uow.meetings.get_instance_by_event_id(event_id)
        return inst.state if inst else None


async def test_pipeline_against_postgres(db_env: Any) -> None:
    from app.domain.enums import JobType, MeetingState
    from app.domain.models import ConferenceRecord, ParsedMeetEvent, Principal
    from app.meetings import service
    from tests.unit.backend.conftest import ORGANIZER, T0, make_event

    container, _clock, parts = db_env
    parts["calendar"].events.append(make_event())
    stats = await service.reconcile(container)
    assert stats["calendar_sync_enqueued"] == 1
    await container.run_due_jobs()
    assert await _state(container) == MeetingState.SCHEDULED
    assert parts["events"].created == ["//meet.googleapis.com/spaces/SPACE1"]

    parts["meet"].records["conferenceRecords/C1"] = ConferenceRecord(
        name="conferenceRecords/C1", space_name="spaces/SPACE1",
        start_time=T0 + timedelta(hours=2, minutes=1))
    for ce, kind, tr in [("ce1", "CONFERENCE_STARTED", None),
                         ("ce1-dup", "CONFERENCE_STARTED", None),
                         ("ce2", "TRANSCRIPT_FILE_GENERATED",
                          "conferenceRecords/C1/transcripts/T1")]:
        parsed = ParsedMeetEvent(kind=kind, event_id=ce, space_name="spaces/SPACE1",
                                 conference_record_name="conferenceRecords/C1",
                                 transcript_name=tr)
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(JobType.HANDLE_MEET_EVENT, f"meet-event:{ce}",
                                   payload={"parsed": parsed.model_dump(mode="json")})
            await uow.commit()
        await container.run_due_jobs()
    assert await _state(container) == MeetingState.PENDING_REVIEW

    async with container.uow_factory() as uow:
        inst = await uow.meetings.get_instance_by_event_id("evt1")
        iid = inst.id
        assert inst.conference_record_name == "conferenceRecords/C1"
    await service.approve_summary(container, Principal(email=ORGANIZER), iid)
    await container.run_due_jobs()
    assert await _state(container) == MeetingState.COMPLETED
    assert len(parts["distributor"].calls) == 1


async def test_ended_meeting_polling_and_no_transcript(db_env: Any) -> None:
    from app.domain.enums import MeetingState
    from app.meetings import service
    from tests.unit.backend.conftest import make_event

    container, clock, parts = db_env
    parts["calendar"].events.append(make_event())
    await service.reconcile(container)
    await container.run_due_jobs()
    clock.advance(hours=4)
    await service.reconcile(container)
    await container.run_due_jobs()
    assert await _state(container) == MeetingState.AWAITING_TRANSCRIPT
    clock.advance(hours=30)
    for _ in range(3):
        await container.run_due_jobs()
    assert await _state(container) == MeetingState.SKIPPED
    assert [n for _, n in parts["notifier"].notices] == ["NO_TRANSCRIPT"]


async def test_concurrent_state_change_conflict_on_postgres(db_env: Any) -> None:
    from app.core.exceptions import ConcurrencyConflict
    from app.domain.enums import MeetingState
    from app.meetings import service
    from app.meetings.lifecycle_service import MeetingLifecycle, commit
    from tests.unit.backend.conftest import make_event

    container, clock, parts = db_env
    parts["calendar"].events.append(make_event())
    await service.reconcile(container)
    await container.run_due_jobs()
    lc = MeetingLifecycle(clock)
    async with container.uow_factory() as a, container.uow_factory() as b:
        ia = await a.meetings.get_instance_by_event_id("evt1")
        ib = await b.meetings.get_instance_by_event_id("evt1")
        await lc.transition(a, ia, MeetingState.IN_PROGRESS)
        await commit(a)

        async def lose_race() -> None:
            # A3 may detect the stale version in set_state (CAS) or at commit (flush).
            await lc.transition(b, ib, MeetingState.CANCELLED)
            await commit(b)

        with pytest.raises(ConcurrencyConflict):
            await lose_race()
    assert await _state(container) == MeetingState.IN_PROGRESS


async def test_preview_and_stuck_sending_flagged(db_env: Any) -> None:
    from app.domain.enums import DeliveryChannel, JobType
    from app.domain.models import ConferenceRecord, ParsedMeetEvent, Principal
    from app.meetings import service
    from tests.unit.backend.conftest import ORGANIZER, T0, make_event

    container, clock, parts = db_env
    parts["calendar"].events.append(make_event())
    await service.reconcile(container)
    await container.run_due_jobs()
    parts["meet"].records["conferenceRecords/C1"] = ConferenceRecord(
        name="conferenceRecords/C1", space_name="spaces/SPACE1",
        start_time=T0 + timedelta(hours=2))
    parsed = ParsedMeetEvent(kind="TRANSCRIPT_FILE_GENERATED", event_id="ce9",
                             conference_record_name="conferenceRecords/C1",
                             transcript_name="conferenceRecords/C1/transcripts/T1")
    async with container.uow_factory() as uow:
        await uow.jobs.enqueue(JobType.HANDLE_MEET_EVENT, "meet-event:ce9",
                               payload={"parsed": parsed.model_dump(mode="json")})
        await uow.commit()
    await container.run_due_jobs()
    async with container.uow_factory() as uow:
        iid = (await uow.meetings.get_instance_by_event_id("evt1")).id
        summary = await uow.summaries.get_latest(iid)
        d = await uow.deliveries.get_or_create(summary.id, iid, DeliveryChannel.EMAIL,
                                               ORGANIZER)
        await uow.commit()
    async with container.uow_factory() as uow:
        assert await uow.deliveries.claim_for_send(d.id) is not None
        await uow.commit()

    preview = await service.preview_summary(container, Principal(email=ORGANIZER), iid)
    assert preview["summary_status"] == "PENDING_REVIEW"
    assert "email" in preview

    clock.advance(days=5)  # row's updated_at (DB now()) is older than now - lease
    stats = await service.reconcile(container)
    assert stats["stale_deliveries"] == 1
