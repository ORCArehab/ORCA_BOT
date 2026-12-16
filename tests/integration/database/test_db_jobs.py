"""JobRepository integration tests: idempotent enqueue, leases, retries."""

from __future__ import annotations

from datetime import timedelta

import pytest
from a3_db_helpers import upsert

from app.core.clock import FrozenClock
from app.core.exceptions import ConcurrencyConflict, NotFoundError
from app.domain.enums import JobStatus, JobType

pytestmark = pytest.mark.integration


async def test_enqueue_is_idempotent(uow_factory, clock: FrozenClock):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        j1, c1 = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, f"analyze:{inst.id}:t1",
                                        meeting_instance_id=inst.id, payload={"a": 1})
        j2, c2 = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, f"analyze:{inst.id}:t1",
                                        payload={"a": 2})
        await uow.commit()
    assert (c1, c2) == (True, False)
    assert j1.id == j2.id
    assert j2.payload == {"a": 1}
    assert j1.status == JobStatus.PENDING
    assert j1.attempts == 0
    assert j1.max_attempts == 6
    assert j1.run_after == clock.now()
    async with uow_factory() as uow:
        j3, c3 = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, f"analyze:{inst.id}:t1")
    assert c3 is False
    assert j3.id == j1.id


async def test_enqueue_rejects_bad_keys(uow_factory):
    async with uow_factory() as uow:
        with pytest.raises(ValueError):
            await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "x" * 513)
        with pytest.raises(ValueError):
            await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "")


async def test_claim_lease_reclaim_complete(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "calendar-sync:sched:202612011200")
        await uow.commit()
    async with uow_factory() as uow:
        claimed = await uow.jobs.claim(job.id, "worker-a", 300)
        await uow.commit()
    assert claimed.status == JobStatus.RUNNING
    assert claimed.attempts == 1
    assert claimed.locked_by == "worker-a"
    assert claimed.locked_until == clock.now() + timedelta(seconds=300)
    async with uow_factory() as uow:
        assert await uow.jobs.claim(job.id, "worker-b", 300) is None  # lease held
        assert [j.id for j in await uow.jobs.list_due()] == []
    clock.advance(seconds=301)  # worker-a "crashed"; lease expired
    async with uow_factory() as uow:
        assert [j.id for j in await uow.jobs.list_due()] == [job.id]
        again = await uow.jobs.claim(job.id, "worker-b", 300)
        await uow.commit()
    assert again.attempts == 2
    assert again.locked_by == "worker-b"
    async with uow_factory() as uow:
        with pytest.raises(ConcurrencyConflict):
            await uow.jobs.complete(job.id, "worker-a")  # lost its lease
    async with uow_factory() as uow:
        await uow.jobs.complete(job.id, "worker-b")
        await uow.jobs.complete(job.id, "worker-b")  # idempotent repeat
        await uow.commit()
        done = await uow.jobs.get(job.id)
    assert done.status == JobStatus.SUCCEEDED
    assert done.locked_by is None
    assert done.completed_at == clock.now()


async def test_future_job_not_due_until_run_after(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.CHECK_TRANSCRIPT, "check-transcript:x:1",
                                        run_after=clock.now() + timedelta(minutes=15))
        await uow.commit()
        assert await uow.jobs.claim(job.id, "w", 60) is None
        assert await uow.jobs.list_due() == []
    clock.advance(minutes=15)
    async with uow_factory() as uow:
        assert (await uow.jobs.claim(job.id, "w", 60)) is not None


async def test_fail_retry_then_permanent(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.DISTRIBUTE_SUMMARY, "distribute:s1")
        await uow.jobs.claim(job.id, "w1", 60)
        retry_at = clock.now() + timedelta(seconds=30)
        await uow.jobs.fail(job.id, "w1", "RateLimited: 429", retry_at=retry_at)
        await uow.commit()
        j = await uow.jobs.get(job.id)
        assert j.status == JobStatus.RETRY_SCHEDULED
        assert j.run_after == retry_at
        assert j.last_error == "RateLimited: 429"
        assert j.locked_by is None
        assert await uow.jobs.claim(job.id, "w2", 60) is None
    clock.advance(seconds=30)
    async with uow_factory() as uow:
        j = await uow.jobs.claim(job.id, "w2", 60)
        assert j.attempts == 2
        await uow.jobs.fail(job.id, "w2", "E" * 5000, retry_at=None)
        await uow.commit()
        j = await uow.jobs.get(job.id)
    assert j.status == JobStatus.FAILED
    assert len(j.last_error) == 2048
    assert j.completed_at is not None


async def test_exhausted_job_with_expired_lease_is_failed(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, "analyze:x:y", max_attempts=1)
        assert (await uow.jobs.claim(job.id, "w1", 10)) is not None
        await uow.commit()
    clock.advance(seconds=11)
    async with uow_factory() as uow:
        assert await uow.jobs.claim(job.id, "w2", 10) is None
        await uow.commit()
        j = await uow.jobs.get(job.id)
    assert j.status == JobStatus.FAILED
    assert "exhausted" in j.last_error


async def test_list_due_order_and_missing_job(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        b, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "b",
                                      run_after=clock.now() - timedelta(minutes=1))
        a, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "a",
                                      run_after=clock.now() - timedelta(minutes=5))
        await uow.commit()
        assert [j.id for j in await uow.jobs.list_due()] == [a.id, b.id]
        assert [j.id for j in await uow.jobs.list_due(limit=1)] == [a.id]
        import uuid
        with pytest.raises(NotFoundError):
            await uow.jobs.complete(uuid.uuid4(), "w")
        assert await uow.jobs.claim(uuid.uuid4(), "w", 10) is None


async def test_cancel_for_instance(uow_factory):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        await uow.jobs.enqueue(JobType.CHECK_TRANSCRIPT, "c1", meeting_instance_id=inst.id)
        done, _ = await uow.jobs.enqueue(JobType.CHECK_TRANSCRIPT, "c2",
                                         meeting_instance_id=inst.id)
        await uow.jobs.claim(done.id, "w", 10)
        await uow.jobs.complete(done.id, "w")
        assert await uow.job_repo.cancel_for_instance(inst.id, reason="test") == 1
        await uow.commit()
        statuses = sorted(j.status for j in await uow.job_repo.list_for_instance(inst.id))
    assert statuses == sorted([JobStatus.CANCELLED, JobStatus.SUCCEEDED])


async def test_extend_lease(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.ANALYZE_MEETING, "analyze:lease:1")
        await uow.jobs.claim(job.id, "w1", 60)
        await uow.commit()
    clock.advance(seconds=50)
    async with uow_factory() as uow:
        assert await uow.job_repo.extend_lease(job.id, "w1", 60) is True
        assert await uow.job_repo.extend_lease(job.id, "other", 60) is False
        await uow.commit()
    clock.advance(seconds=50)  # would have expired without the heartbeat
    async with uow_factory() as uow:
        assert await uow.jobs.claim(job.id, "w2", 60) is None
    clock.advance(seconds=61)
    async with uow_factory() as uow:
        assert await uow.job_repo.extend_lease(job.id, "w1", 60) is False  # already expired
