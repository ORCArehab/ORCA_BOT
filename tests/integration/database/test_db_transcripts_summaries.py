"""TranscriptRepository + SummaryRepository integration tests."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from a3_db_helpers import analysis_result, upsert
from pydantic import SecretStr

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.database.repositories import transcript_sha256
from app.database.session import create_uow_factory
from app.domain.enums import Certainty, SummaryStatus, TranscriptPersistence
from tests.fixtures.synthetic import load_transcript_refs, synthetic_transcript

pytestmark = pytest.mark.integration


async def test_ref_round_trip(uow_factory):
    inst, _ = await upsert(uow_factory)
    refs = load_transcript_refs()
    async with uow_factory() as uow:
        assert await uow.transcripts.get_ref(inst.id) is None
        await uow.transcripts.upsert_ref(inst.id, refs["single"])
        await uow.transcripts.upsert_ref(inst.id, refs["single"])  # idempotent
        await uow.commit()
        got = await uow.transcripts.get_ref(inst.id)
    assert got == refs["single"]


async def test_reference_only_never_stores_content(uow_factory):
    inst, _ = await upsert(uow_factory)
    t = synthetic_transcript(load_transcript_refs()["single"])
    async with uow_factory() as uow:
        await uow.transcripts.store_content(inst.id, t, expires_at=None)
        await uow.commit()
        assert await uow.transcripts.load_content(inst.id) is None
        from sqlalchemy import select

        from app.database.models import MeetingTranscript
        row = (await uow.session.scalars(select(MeetingTranscript))).one()
    assert row.content is None
    assert row.content_sha256 == transcript_sha256(t)
    assert row.segment_count == 6


async def _factory(db_settings: Settings, clock: FrozenClock, mode: TranscriptPersistence):
    settings = db_settings.model_copy(update={"transcript_persistence": mode})
    return create_uow_factory(settings, clock=clock)


async def test_temporary_content_capped_expires_and_purges(db_settings, clock):
    engine, factory = await _factory(db_settings, clock, TranscriptPersistence.TEMPORARY)
    try:
        inst, _ = await upsert(factory)
        t = synthetic_transcript(load_transcript_refs()["single"])
        async with factory() as uow:
            await uow.transcripts.store_content(
                inst.id, t, expires_at=clock.now() + timedelta(days=365))
            await uow.commit()
            loaded = await uow.transcripts.load_content(inst.id)
            from sqlalchemy import select

            from app.database.models import MeetingTranscript
            row = (await uow.session.scalars(select(MeetingTranscript))).one()
        assert loaded == t
        assert row.content_expires_at == clock.now() + timedelta(days=7)  # retention cap
        clock.advance(days=7, seconds=1)
        async with factory() as uow:
            assert await uow.transcripts.load_content(inst.id) is None  # expired, not purged
            assert await uow.transcripts.purge_expired(clock.now()) == 1
            assert await uow.transcripts.purge_expired(clock.now()) == 0
            await uow.commit()
            row = (await uow.session.scalars(select(MeetingTranscript))).one()
            assert await uow.transcripts.get_ref(inst.id) is not None  # reference kept
        assert row.content is None
        assert row.purged_at == clock.now()
    finally:
        await engine.dispose()


async def test_persistent_content_without_expiry(db_settings, clock):
    engine, factory = await _factory(db_settings, clock, TranscriptPersistence.PERSISTENT)
    try:
        inst, _ = await upsert(factory)
        t = synthetic_transcript()
        async with factory() as uow:
            await uow.transcripts.store_content(inst.id, t, expires_at=None)
            await uow.commit()
        clock.advance(days=400)
        async with factory() as uow:
            assert await uow.transcripts.purge_expired(clock.now()) == 0
            assert await uow.transcripts.load_content(inst.id) == t
    finally:
        await engine.dispose()


async def test_summary_revisions_children_and_status(uow_factory, clock):
    inst, _ = await upsert(uow_factory)
    result = analysis_result()
    async with uow_factory() as uow:
        s1 = await uow.summaries.create(inst.id, result, transcript_sha256="ab" * 32,
                                        expires_at=clock.now() + timedelta(days=365),
                                        status="PENDING_REVIEW")
        s2 = await uow.summaries.create(inst.id, analysis_result(decisions=1, actions=0),
                                        transcript_sha256=None, expires_at=None, status="DRAFT")
        await uow.commit()
        decisions = await uow.summary_repo.list_decisions(s1.id)
        actions = await uow.summary_repo.list_action_items(s1.id)
    assert (s1.revision, s2.revision) == (1, 2)
    assert s1.status == SummaryStatus.PENDING_REVIEW
    assert s1.analysis["meeting_title"] == "Q1 Planning Sync"
    assert s1.warnings == ["synthetic warning"]
    assert s1.input_tokens == 1200
    assert [d.position for d in decisions] == [0, 1]
    assert decisions[0].segment_refs == ["T0003", "T0004"]
    assert actions[0].assignee_email == "jordan.lee@orcarehab.com"
    assert actions[0].assignment_certainty == Certainty.EXPLICIT
    async with uow_factory() as uow:
        latest = await uow.summaries.get_latest(inst.id)
        assert latest.id == s2.id
        await uow.summaries.set_status(s1.id, "APPROVED", reviewed_by="Alex.Rivera@orcarehab.com")
        await uow.commit()
        got = await uow.summaries.get(s1.id)
    assert got.status == SummaryStatus.APPROVED
    assert got.reviewed_by == "alex.rivera@orcarehab.com"
    assert got.reviewed_at == clock.now()


async def test_summary_errors(uow_factory):
    async with uow_factory() as uow:
        with pytest.raises(NotFoundError):
            await uow.summaries.create(uuid.uuid4(), analysis_result(), transcript_sha256=None,
                                       expires_at=None, status="DRAFT")
    async with uow_factory() as uow:
        with pytest.raises(NotFoundError):
            await uow.summaries.set_status(uuid.uuid4(), "APPROVED")
        with pytest.raises(ValueError):
            await uow.summaries.set_status(uuid.uuid4(), "NOT_A_STATUS")
        assert await uow.summaries.get(uuid.uuid4()) is None
        assert await uow.summaries.get_latest(uuid.uuid4()) is None


def test_settings_secret_is_not_in_repr(db_settings):
    assert "postgresql" not in repr(db_settings.database_url)
    assert isinstance(db_settings.database_url, SecretStr)
