"""Concurrency guarantees under real PostgreSQL row locking (READ COMMITTED).

Each competitor uses its OWN UnitOfWork (session + connection). An asyncio.Barrier releases
them together; the winner holds its transaction open briefly so losers really block on the
row lock and then re-evaluate the WHERE clause against the committed row.
"""

from __future__ import annotations

import asyncio

import pytest
from a3_db_helpers import EVENTS, analysis_result, upsert
from sqlalchemy import func, select

from app.core.exceptions import ConcurrencyConflict
from app.database.models import MeetingInstance, NotificationDelivery, ProcessingJob
from app.domain.enums import (
    DeliveryChannel,
    DeliveryStatus,
    JobStatus,
    JobType,
    MeetingState,
    Sensitivity,
)
from tests.fixtures.synthetic import BOT_EMAIL, ORG_DOMAIN

pytestmark = pytest.mark.integration
N = 6  # <= pool_size + max_overflow configured in conftest


async def _race(n, body):
    barrier = asyncio.Barrier(n)

    async def runner(i):
        return await body(i, barrier)

    return await asyncio.gather(*(runner(i) for i in range(n)), return_exceptions=True)


async def test_concurrent_job_claims_exactly_one_wins(uow_factory):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, "analyze:race:1")
        await uow.commit()

    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            claimed = await uow.jobs.claim(job.id, f"worker-{i}", 300)
            await asyncio.sleep(0.05)
            await uow.commit()
            return claimed

    results = await _race(N, body)
    assert not [r for r in results if isinstance(r, BaseException)], results
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    async with uow_factory() as uow:
        final = await uow.jobs.get(job.id)
    assert final.status == JobStatus.RUNNING
    assert final.attempts == 1
    assert final.locked_by == winners[0].locked_by


async def test_concurrent_state_updates_one_conflict(uow_factory):
    inst, _ = await upsert(uow_factory)

    async def body(i, barrier):
        async with uow_factory() as uow:
            mine = await uow.meetings.get_instance(inst.id)  # both read version 1
            await barrier.wait()
            target = MeetingState.INVITED if i == 0 else MeetingState.SKIPPED
            await uow.meetings.set_state(mine, target)
            await asyncio.sleep(0.05)
            await uow.commit()
            return target

    results = await _race(2, body)
    conflicts = [r for r in results if isinstance(r, ConcurrencyConflict)]
    oks = [r for r in results if isinstance(r, MeetingState)]
    assert len(conflicts) == 1, results
    assert len(oks) == 1, results
    async with uow_factory() as uow:
        final = await uow.meetings.get_instance(inst.id)
    assert final.version == 2
    assert final.state == oks[0]


async def test_concurrent_orm_flush_also_conflicts(uow_factory):
    """Plain attribute edits + commit are protected by version_id_col too."""
    inst, _ = await upsert(uow_factory)

    async def body(i, barrier):
        async with uow_factory() as uow:
            mine = await uow.meetings.get_instance(inst.id)
            await barrier.wait()
            mine.state_reason = f"writer-{i}"
            await uow.commit()
            return i

    results = await _race(2, body)
    assert sum(isinstance(r, ConcurrencyConflict) for r in results) == 1, results


async def test_concurrent_delivery_claims_one_sending(uow_factory):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        s = await uow.summaries.create(inst.id, analysis_result(), transcript_sha256=None,
                                       expires_at=None, status="APPROVED")
        d = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.CHAT, "spaces/S")
        await uow.commit()

    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            got = await uow.deliveries.claim_for_send(d.id)
            await asyncio.sleep(0.05)
            await uow.commit()
            return got

    results = await _race(N, body)
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert sum(r is not None for r in results) == 1
    async with uow_factory() as uow:
        row = await uow.delivery_repo.get(d.id)
    assert row.status == DeliveryStatus.SENDING
    assert row.attempts == 1


async def test_concurrent_idempotent_enqueue_single_row(uow_factory):
    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            job, created = await uow.jobs.enqueue(JobType.HANDLE_MEET_EVENT, "meet-event:ce-1",
                                                  payload={"i": i})
            await asyncio.sleep(0.02)
            await uow.commit()
            return job.id, created

    results = await _race(N, body)
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert sum(created for _, created in results) == 1
    assert len({jid for jid, _ in results}) == 1
    async with uow_factory() as uow:
        n = (await uow.session.execute(select(func.count()).select_from(ProcessingJob))).scalar()
    assert n == 1


async def test_concurrent_delivery_get_or_create_single_row(uow_factory):
    inst, _ = await upsert(uow_factory)

    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            d = await uow.deliveries.get_or_create(None, inst.id, DeliveryChannel.EMAIL,
                                                   "Alex.Rivera@orcarehab.com",
                                                   kind="NO_TRANSCRIPT")
            await uow.commit()
            return d.id

    results = await _race(N, body)
    assert len(set(results)) == 1, results
    async with uow_factory() as uow:
        n = (await uow.session.execute(
            select(func.count()).select_from(NotificationDelivery))).scalar()
    assert n == 1


async def test_concurrent_summary_creates_distinct_revisions(uow_factory):
    inst, _ = await upsert(uow_factory)

    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            s = await uow.summaries.create(inst.id, analysis_result(), transcript_sha256=None,
                                           expires_at=None, status="DRAFT")
            await asyncio.sleep(0.02)
            await uow.commit()
            return s.revision

    results = await _race(3, body)
    assert sorted(results) == [1, 2, 3], results


async def test_concurrent_message_number_single_acceptance(uow_factory):
    async with uow_factory() as uow:
        await uow.subscriptions.upsert("CALENDAR_WATCH", "primary", external_id="chan-race")
        await uow.commit()

    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            ok = await uow.subscriptions.record_message_number("chan-race", 7)
            await asyncio.sleep(0.02)
            await uow.commit()
            return ok

    results = await _race(N, body)
    assert results.count(True) == 1, results
    assert results.count(False) == N - 1, results


async def test_concurrent_upsert_same_event_creates_once(uow_factory):
    async def body(i, barrier):
        async with uow_factory() as uow:
            await barrier.wait()
            inst, created = await uow.meetings.upsert_from_event(
                EVENTS["external_participant"], sensitivity=Sensitivity.STANDARD,
                internal_domains={ORG_DOMAIN}, bot_email=BOT_EMAIL)
            await asyncio.sleep(0.02)
            await uow.commit()
            return inst.id, created

    results = await _race(4, body)
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert sum(c for _, c in results) == 1
    assert len({i for i, _ in results}) == 1
    async with uow_factory() as uow:
        n = (await uow.session.execute(
            select(func.count()).select_from(MeetingInstance))).scalar()
    assert n == 1
