"""Retention sweep, data deletion on request, and processing history."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from a3_db_helpers import analysis_result, upsert
from sqlalchemy import func, select, update

from app.core.exceptions import NotFoundError
from app.database.models import (
    ActionItemRow,
    AuditEvent,
    MeetingDecision,
    MeetingInstance,
    MeetingParticipant,
    MeetingSummary,
    MeetingTranscript,
    NotificationDelivery,
)
from app.database.retention import delete_meeting_data, get_processing_history, run_retention
from app.database.session import create_uow_factory
from app.domain.enums import AuditAction, DeliveryChannel, JobStatus, JobType, MeetingState
from app.domain.enums import TranscriptPersistence as TP
from app.domain.models import AuditRecord
from tests.fixtures.synthetic import synthetic_transcript

pytestmark = pytest.mark.integration


async def _count(uow, model) -> int:
    return (await uow.session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_run_retention(db_settings, clock):
    settings = db_settings.model_copy(update={"transcript_persistence": TP.TEMPORARY})
    engine, factory = create_uow_factory(settings, clock=clock)
    try:
        a, _ = await upsert(factory, "single")
        b, _ = await upsert(factory, "hr_sensitive")
        now = clock.now()
        async with factory() as uow:
            await uow.transcripts.store_content(a.id, synthetic_transcript(), expires_at=None)
            await uow.commit()
        clock.advance(days=3)
        async with factory() as uow:
            # requested 30 days, capped to transcript_retention_days (7) => expires T0+10d
            await uow.transcripts.store_content(b.id, synthetic_transcript(),
                                                expires_at=clock.now() + timedelta(days=30))
            expired = await uow.summaries.create(a.id, analysis_result(), transcript_sha256=None,
                                                 expires_at=now + timedelta(days=1),
                                                 status="APPROVED")
            kept = await uow.summaries.create(b.id, analysis_result(), transcript_sha256=None,
                                              expires_at=now + timedelta(days=365),
                                              status="APPROVED")
            legacy = await uow.summaries.create(b.id, analysis_result(), transcript_sha256=None,
                                                expires_at=None, status="DRAFT")
            await uow.deliveries.get_or_create(expired.id, a.id, DeliveryChannel.EMAIL,
                                               "alex.rivera@orcarehab.com")
            await uow.audit.append(AuditRecord(action=AuditAction.SUMMARY_VIEWED, actor="t",
                                               occurred_at=now - timedelta(days=2191)))
            await uow.audit.append(AuditRecord(action=AuditAction.SUMMARY_VIEWED, actor="t",
                                               occurred_at=now - timedelta(days=10)))
            old_job, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "old-job")
            await uow.commit()
            # age the legacy (no expiry) summary and the finished job beyond 365 days
            await uow.session.execute(update(MeetingSummary).where(
                MeetingSummary.id == legacy.id).values(created_at=now - timedelta(days=400)))
            await uow.session.execute(update(type(old_job)).where(
                type(old_job).id == old_job.id).values(status=JobStatus.SUCCEEDED,
                                                       updated_at=now - timedelta(days=400)))
            await uow.commit()

        clock.advance(days=5)  # T0+8d: a (T0+7d) expired, b (T0+10d) kept; `expired` gone
        async with factory() as uow:
            report = await run_retention(uow, clock.now(), settings)
            await uow.commit()
            remaining = {s.id for s in (await uow.session.scalars(select(MeetingSummary))).all()}
            transcripts = {t.meeting_instance_id: t for t in
                           (await uow.session.scalars(select(MeetingTranscript))).all()}
            n_dec = await _count(uow, MeetingDecision)
            n_act = await _count(uow, ActionItemRow)
            n_del = await _count(uow, NotificationDelivery)
            purge_events = (await uow.session.scalars(select(AuditEvent).where(
                AuditEvent.action == AuditAction.TRANSCRIPT_PURGED))).all()
            sweep = (await uow.session.scalars(select(AuditEvent).where(
                AuditEvent.target == "retention_sweep"))).all()
        assert report.transcripts_purged == 1
        assert report.summaries_deleted == 2
        assert report.audit_events_deleted == 1
        assert report.jobs_deleted == 1
        assert remaining == {kept.id}
        assert a.id not in transcripts  # a lost its only summary -> scrubbed tombstone
        assert transcripts[b.id].content is not None
        assert n_dec == 2
        assert n_act == 2
        assert n_del == 0  # SUMMARY delivery cascaded with its summary
        assert [e.meeting_instance_id for e in purge_events] == [a.id]
        assert len(sweep) == 1
        assert sweep[0].details["summaries_deleted"] == 2
        assert report.instances_scrubbed == 1  # a only (b still has `kept`)

        async with factory() as uow:  # idempotent second run
            again = await run_retention(uow, clock.now(), settings)
        assert (again.transcripts_purged, again.summaries_deleted) == (0, 0)
    finally:
        await engine.dispose()


async def _seed_full(uow_factory, key="single"):
    inst, _ = await upsert(uow_factory, key)
    async with uow_factory() as uow:
        await uow.transcripts.upsert_ref(inst.id, synthetic_transcript().ref)
        s = await uow.summaries.create(inst.id, analysis_result(), transcript_sha256=None,
                                       expires_at=None, status="APPROVED")
        await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                           "alex.rivera@orcarehab.com")
        await uow.jobs.enqueue(JobType.DISTRIBUTE_SUMMARY, f"distribute:{s.id}",
                               meeting_instance_id=inst.id)
        await uow.audit.append(AuditRecord(action=AuditAction.AI_ANALYSIS_COMPLETED,
                                           actor="system", meeting_instance_id=inst.id))
        await uow.commit()
    return inst


async def test_soft_delete_meeting_data(uow_factory):
    inst = await _seed_full(uow_factory)
    async with uow_factory() as uow:
        report = await delete_meeting_data(uow, inst.id, "alex.rivera@orcarehab.com",
                                           reason="organizer request")
        await uow.commit()
    assert report.hard is False
    assert (report.summaries_deleted, report.transcripts_deleted, report.deliveries_deleted,
            report.jobs_cancelled) == (1, 1, 1, 1)
    assert report.participants_deleted == 3
    async with uow_factory() as uow:
        row = await uow.meetings.get_instance(inst.id)
        assert row.deleted_at is not None
        assert row.title is None
        assert await _count(uow, MeetingSummary) == 0
        assert await _count(uow, MeetingParticipant) == 0
        hist = await get_processing_history(uow, inst.id)
        assert await uow.meetings.list_in_states([MeetingState.DISCOVERED]) == []
    assert [e.action for e in hist.audit_events] == [AuditAction.AI_ANALYSIS_COMPLETED,
                                                     AuditAction.DATA_DELETED]
    assert hist.audit_events[-1].actor == "alex.rivera@orcarehab.com"
    assert hist.audit_events[-1].details["mode"] == "soft"
    assert [j.status for j in hist.jobs] == [JobStatus.CANCELLED]
    # calendar sync must not resurrect a deleted instance
    again, created = await upsert(uow_factory)
    assert created is False
    assert again.deleted_at is not None
    assert again.title is None
    async with uow_factory() as uow:
        assert await _count(uow, MeetingParticipant) == 0


async def test_hard_delete_meeting_data(uow_factory):
    inst = await _seed_full(uow_factory)
    async with uow_factory() as uow:
        report = await delete_meeting_data(uow, inst.id, "taylor.brooks@orcarehab.com", hard=True)
        await uow.commit()
        assert await _count(uow, MeetingInstance) == 0
        hist = await get_processing_history(uow, inst.id)
    assert report.hard is True
    assert hist.jobs == ()  # cascaded with the instance
    assert hist.audit_events[-1].action == AuditAction.DATA_DELETED  # audit survives
    async with uow_factory() as uow:
        with pytest.raises(NotFoundError):
            await delete_meeting_data(uow, uuid.uuid4(), "x@orcarehab.com")


async def test_retention_requires_sqlalchemy_uow(db_settings, clock):
    class Fake:
        session = object()

    with pytest.raises(TypeError):
        await run_retention(Fake(), clock.now(), db_settings)  # type: ignore[arg-type]


async def _summary_for(uow_factory, inst, clock, *, days):
    async with uow_factory() as uow:
        s = await uow.summaries.create(inst.id, analysis_result(), transcript_sha256=None,
                                       expires_at=clock.now() + timedelta(days=days),
                                       status="APPROVED")
        await uow.commit()
    return s


async def test_retention_scrubs_meeting_metadata(uow_factory, db_settings, clock):
    from app.database.models import Meeting, MeetingPermissionRow
    from app.domain.enums import MeetingPermission

    single, _ = await upsert(uow_factory, "single")
    rec1, _ = await upsert(uow_factory, "recurring_1")
    rec2, _ = await upsert(uow_factory, "recurring_2")
    await _summary_for(uow_factory, single, clock, days=1)
    await _summary_for(uow_factory, rec1, clock, days=1)
    await _summary_for(uow_factory, rec2, clock, days=365)
    async with uow_factory() as uow:
        await uow.meeting_repo.grant_permission(single.id, "riley.chen@orcarehab.com",
                                                MeetingPermission.VIEW_SUMMARY,
                                                granted_by="alex.rivera@orcarehab.com")
        await uow.commit()
    clock.advance(days=2)
    async with uow_factory() as uow:
        report = await run_retention(uow, clock.now(), db_settings)
        await uow.commit()
    assert report.instances_scrubbed == 2
    assert report.series_titles_scrubbed == 1  # single's series; ops series still has rec2
    async with uow_factory() as uow:
        s = await uow.meetings.get_instance(single.id)
        r1 = await uow.meetings.get_instance(rec1.id)
        r2 = await uow.meetings.get_instance(rec2.id)
        titles = {m.ical_uid: m.title for m in (await uow.session.scalars(select(Meeting))).all()}
        parts = {p.meeting_instance_id for p in
                 (await uow.session.scalars(select(MeetingParticipant))).all()}
        n_perm = await _count(uow, MeetingPermissionRow)
        audits = (await uow.session.scalars(select(AuditEvent).where(
            AuditEvent.action == AuditAction.DATA_DELETED,
            AuditEvent.meeting_instance_id.is_not(None)))).all()
    for tomb in (s, r1):
        assert tomb.deleted_at == clock.now()
        assert tomb.title is None
        assert tomb.state_reason == "retention expired"
    assert r2.deleted_at is None
    assert r2.title == "Weekly Ops Standup"
    assert parts == {r2.id}
    assert n_perm == 0
    assert titles["synth_single_001@google.com"] is None
    assert titles["synth_rec_ops@google.com"] == "Weekly Ops Standup"
    assert {a.meeting_instance_id for a in audits} == {single.id, rec1.id}
    assert all(a.actor == "system:retention" for a in audits)
    again, created = await upsert(uow_factory, "single")  # tombstone not resurrected
    assert created is False
    assert again.title is None


async def test_retention_scrubs_old_instances_without_summary(uow_factory, db_settings, clock):
    old, _ = await upsert(uow_factory, "external_organizer")  # e.g. SKIPPED, never summarized
    recent, _ = await upsert(uow_factory, "hr_sensitive")
    clock.set(old.end_time + timedelta(days=db_settings.summary_retention_days, seconds=1))
    async with uow_factory() as uow:
        await uow.session.execute(update(MeetingInstance).where(
            MeetingInstance.id == recent.id).values(end_time=clock.now()))
        await uow.commit()
        report = await run_retention(uow, clock.now(), db_settings)
        await uow.commit()
        o = await uow.meetings.get_instance(old.id)
        r = await uow.meetings.get_instance(recent.id)
    assert report.instances_scrubbed == 1
    assert o.deleted_at is not None
    assert o.title is None
    assert r.deleted_at is None


async def test_delete_meeting_data_scrubs_series_title(uow_factory):
    from app.database.models import Meeting

    inst = await _seed_full(uow_factory)
    async with uow_factory() as uow:
        await delete_meeting_data(uow, inst.id, "alex.rivera@orcarehab.com")
        await uow.commit()
        meeting = (await uow.session.scalars(select(Meeting))).one()
    assert meeting.title is None
