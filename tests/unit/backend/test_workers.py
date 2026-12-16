from __future__ import annotations

import random
import uuid
from datetime import timedelta
from typing import Any

import pytest

from app.core.exceptions import (
    AIProviderError,
    ConcurrencyConflict,
    CredentialsExpired,
    RateLimited,
)
from app.domain.enums import JobStatus, JobType
from app.meetings.registry import default_registry
from app.workers.dispatchers import CloudTasksDispatcher, InlineDispatcher, safe_dispatch
from app.workers.jobs import JobContext, JobHandler, backoff_seconds, next_retry_at
from app.workers.runner import JobOutcome, JobRunner
from tests.unit.backend.conftest import T0, Env, make_settings


def test_registry_covers_every_job_type() -> None:
    assert set(default_registry()) == set(JobType)


# ---------------------------------------------------------------------------------------------
# backoff / retry policy
# ---------------------------------------------------------------------------------------------


def test_backoff_is_exponential_capped_with_bounded_jitter() -> None:
    s = make_settings(job_backoff_base_seconds=30, job_backoff_max_seconds=600)
    rng = random.Random(1)
    for attempt, expected in [(1, 30), (2, 60), (3, 120), (4, 240), (5, 480), (6, 600), (9, 600)]:
        d = backoff_seconds(attempt, s, rng)
        assert expected <= d <= expected * 1.2


def test_backoff_honours_retry_after_and_caps_conflicts() -> None:
    s = make_settings(job_backoff_base_seconds=30)
    assert backoff_seconds(1, s, random.Random(1), retry_after=900) == 900
    assert backoff_seconds(5, s, random.Random(1), conflict=True) <= 6.0


def test_next_retry_at_permanent_cases() -> None:
    s = make_settings()
    assert next_retry_at(CredentialsExpired("x"), attempts=1, max_attempts=5, now=T0,
                         settings=s) is None
    assert next_retry_at(AIProviderError("x"), attempts=5, max_attempts=5, now=T0,
                         settings=s) is None
    at = next_retry_at(RateLimited("x", retry_after_seconds=120), attempts=1, max_attempts=5,
                       now=T0, settings=s)
    assert at is not None
    assert at >= T0 + timedelta(seconds=120)


# ---------------------------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------------------------


def _runner(env: Env, handler: Any, hook: Any = None) -> JobRunner:
    reg = {JobType.RETENTION_SWEEP: JobHandler(handler, hook)}
    runner = JobRunner(env.container, reg, worker_id="w1", rng=random.Random(3))
    env.container.set_runner(runner)
    return runner


async def test_runner_success_and_duplicate_dispatch_is_noop(env: Env) -> None:
    calls: list[uuid.UUID] = []

    async def handler(ctx: JobContext) -> None:
        calls.append(ctx.job.id)

    runner = _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k1")
    assert await runner.run(job.id) == JobOutcome.SUCCEEDED
    assert await runner.run(job.id) == JobOutcome.NOT_CLAIMED
    assert calls == [job.id]
    assert env.store.jobs[job.id].status == JobStatus.SUCCEEDED


async def test_runner_retryable_error_schedules_retry_and_redispatches(env: Env) -> None:
    async def handler(ctx: JobContext) -> None:
        raise AIProviderError("provider 503")

    runner = _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k2", max_attempts=2)
    assert await runner.run(job.id) == JobOutcome.RETRY_SCHEDULED
    row = env.store.jobs[job.id]
    assert row.status == JobStatus.RETRY_SCHEDULED
    assert row.last_error == "AI_PROVIDER_ERROR: provider 503"
    assert row.run_after >= T0 + timedelta(seconds=30)
    assert env.dispatcher.dispatched[-1].dedupe_suffix == "a2"
    # not due yet
    assert await runner.run(job.id) == JobOutcome.NOT_CLAIMED
    env.clock.advance(hours=1)
    assert await runner.run(job.id) == JobOutcome.FAILED  # attempts exhausted
    assert env.store.jobs[job.id].status == JobStatus.FAILED


async def test_runner_permanent_error_calls_failure_hook_once(env: Env) -> None:
    hooked: list[str] = []

    async def handler(ctx: JobContext) -> None:
        raise CredentialsExpired("refresh token revoked")

    async def hook(ctx: JobContext, err: Any) -> None:
        hooked.append(err.code)

    runner = _runner(env, handler, hook)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k3")
    assert await runner.run(job.id) == JobOutcome.FAILED
    assert hooked == ["CREDENTIALS_EXPIRED"]


async def test_runner_unexpected_exception_is_retryable_and_message_not_persisted(
        env: Env) -> None:
    async def handler(ctx: JobContext) -> None:
        raise RuntimeError("secret transcript text should never be stored")

    runner = _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k4")
    assert await runner.run(job.id) == JobOutcome.RETRY_SCHEDULED
    err = env.store.jobs[job.id].last_error or ""
    assert "RuntimeError" in err
    assert "transcript" not in err


async def test_runner_maps_stale_data_to_short_conflict_retry(env: Env) -> None:
    from sqlalchemy.orm.exc import StaleDataError

    async def handler(ctx: JobContext) -> None:
        raise StaleDataError("race")

    runner = _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k5")
    assert await runner.run(job.id) == JobOutcome.RETRY_SCHEDULED
    row = env.store.jobs[job.id]
    assert row.last_error is not None
    assert row.last_error.startswith("CONCURRENCY_CONFLICT")
    assert row.run_after <= T0 + timedelta(seconds=6)


async def test_runner_reclaims_expired_lease(env: Env) -> None:
    async def handler(ctx: JobContext) -> None:
        return None

    runner = _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "k6")
    async with env.container.uow_factory() as uow:  # simulate a crashed worker
        assert await uow.jobs.claim(job.id, "dead-worker", 60) is not None
    assert await runner.run(job.id) == JobOutcome.NOT_CLAIMED
    env.clock.advance(seconds=61)
    assert await runner.run(job.id) == JobOutcome.SUCCEEDED


async def test_runner_without_handler_fails_permanently(env: Env) -> None:
    runner = JobRunner(env.container, {}, worker_id="w")
    job = await env.enqueue(JobType.CALENDAR_SYNC, "k7")
    assert await runner.run(job.id) == JobOutcome.FAILED


async def test_handler_enqueued_jobs_dispatched_after_success(env: Env) -> None:
    async def handler(ctx: JobContext) -> None:
        async with ctx.container.uow_factory() as uow:
            await ctx.enqueuer.enqueue(uow, JobType.CALENDAR_SYNC, "child")
            await uow.commit()

    _runner(env, handler)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "parent")
    await env.container.run_job(job.id)
    child = env.store.jobs_of(JobType.CALENDAR_SYNC)[0]
    assert any(d.job_id == child.id for d in env.dispatcher.dispatched)


async def test_run_due_jobs_respects_max_iterations(env: Env) -> None:
    async def handler(ctx: JobContext) -> None:
        raise ConcurrencyConflict("always")

    _runner(env, handler)
    await env.enqueue(JobType.RETENTION_SWEEP, "loop", max_attempts=50)
    assert await env.drain(5) == 1  # retry is scheduled in the future -> not due again


# ---------------------------------------------------------------------------------------------
# dispatchers
# ---------------------------------------------------------------------------------------------


async def test_inline_dispatcher_auto_run() -> None:
    import asyncio

    ran: list[uuid.UUID] = []

    async def runner(job_id: uuid.UUID) -> None:
        ran.append(job_id)

    d = InlineDispatcher(auto_run=True)
    d.bind_runner(runner)
    jid = uuid.uuid4()
    await d.dispatch(jid)
    await asyncio.sleep(0.01)
    assert ran == [jid]
    await d.aclose()


class _FakeTasksClient:
    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.exc = exc

    async def create_task(self, *, parent: str, task: Any) -> Any:
        self.calls.append({"parent": parent, "task": task})
        if self.exc is not None:
            raise self.exc
        return task


async def test_cloud_tasks_dispatcher_builds_oidc_http_task() -> None:
    from google.cloud import tasks_v2

    from app.core.clock import FrozenClock

    s = make_settings(gcp_project_id="orca-proj", tasks_location="us-central1",
                      tasks_queue="orca-ai-jobs", public_base_url="https://orca.example.com/",
                      tasks_invoker_service_account="tasks@orca-proj.iam.gserviceaccount.com",
                      push_auth_audience="https://orca.example.com")
    client = _FakeTasksClient()
    d = CloudTasksDispatcher(s, clock=FrozenClock(T0), client_factory=lambda: client)
    jid = uuid.uuid4()
    await d.dispatch(jid, delay_seconds=90, dedupe_suffix="a2")
    call = client.calls[0]
    task = call["task"]
    assert call["parent"] == "projects/orca-proj/locations/us-central1/queues/orca-ai-jobs"
    assert task.name.startswith(call["parent"] + "/tasks/")
    assert task.name.endswith(f"{jid.hex}-a2")
    assert task.http_request.url == "https://orca.example.com/internal/tasks/run-job"
    assert task.http_request.http_method == tasks_v2.HttpMethod.POST
    assert task.http_request.oidc_token.service_account_email == \
        "tasks@orca-proj.iam.gserviceaccount.com"
    assert task.http_request.oidc_token.audience == "https://orca.example.com"
    assert str(jid) in task.http_request.body.decode()
    assert task.schedule_time.timestamp() == pytest.approx((T0 + timedelta(seconds=90))
                                                           .timestamp())
    # deterministic names → dedupe
    assert CloudTasksDispatcher.task_id(jid, "a2") == CloudTasksDispatcher.task_id(jid, "a2")
    assert CloudTasksDispatcher.task_id(jid, "a2") != CloudTasksDispatcher.task_id(jid, "a3")


async def test_cloud_tasks_already_exists_is_swallowed_and_errors_are_safe() -> None:
    from google.api_core import exceptions as gexc

    s = make_settings()
    d = CloudTasksDispatcher(s, client_factory=lambda: _FakeTasksClient(gexc.AlreadyExists("x")))
    await d.dispatch(uuid.uuid4())
    d2 = CloudTasksDispatcher(s, client_factory=lambda: _FakeTasksClient(
        gexc.ServiceUnavailable("down")))
    assert await safe_dispatch(d2, uuid.uuid4(), dedupe_suffix="a1") is False


async def test_lost_lease_cancels_handler_without_commit(env: Env) -> None:
    import asyncio

    committed: list[str] = []

    async def slow(ctx: JobContext) -> None:
        await asyncio.sleep(0.5)
        committed.append("should not happen")

    reg = {JobType.RETENTION_SWEEP: JobHandler(slow)}
    runner = JobRunner(env.container, reg, worker_id="w1", heartbeat_interval=0.02)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "slow")
    env.store.lease_extensions_fail = True
    assert await runner.run(job.id) == JobOutcome.LEASE_LOST
    assert committed == []
    assert env.store.jobs[job.id].status == JobStatus.RUNNING  # owner/lease expiry decides


async def test_heartbeat_extends_lease_while_running(env: Env) -> None:
    import asyncio

    async def slow(ctx: JobContext) -> None:
        await asyncio.sleep(0.1)

    reg = {JobType.RETENTION_SWEEP: JobHandler(slow)}
    runner = JobRunner(env.container, reg, worker_id="w1", heartbeat_interval=0.02)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "slow-ok")
    assert await runner.run(job.id) == JobOutcome.SUCCEEDED


async def test_complete_after_lease_stolen_is_noop(env: Env) -> None:
    hooked: list[str] = []

    async def steal(ctx: JobContext) -> None:
        env.store.jobs[ctx.job.id].locked_by = "other-worker"

    async def failing(ctx: JobContext) -> None:
        env.store.jobs[ctx.job.id].locked_by = "other-worker"
        raise CredentialsExpired("x")

    async def hook(ctx: JobContext, err: Any) -> None:
        hooked.append(err.code)

    runner = _runner(env, steal)
    job = await env.enqueue(JobType.RETENTION_SWEEP, "stolen")
    assert await runner.run(job.id) == JobOutcome.LEASE_LOST
    runner = _runner(env, failing, hook)
    job2 = await env.enqueue(JobType.RETENTION_SWEEP, "stolen2")
    assert await runner.run(job2.id) == JobOutcome.LEASE_LOST
    assert hooked == []  # hook only for the lease holder


def test_only_unique_violations_are_retryable() -> None:
    from sqlalchemy.exc import IntegrityError

    from app.workers.runner import normalize_error

    class U(Exception):
        sqlstate = "23505"

    class F(Exception):
        sqlstate = "23503"

    assert normalize_error(IntegrityError("s", {}, U())).retryable
    assert not normalize_error(IntegrityError("s", {}, F())).retryable
