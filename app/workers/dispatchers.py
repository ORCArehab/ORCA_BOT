"""TaskDispatcher implementations.

* ``InlineDispatcher`` — local/test: records dispatches; optionally runs jobs in-process
  (``auto_run``) via the bound job runner. Tests normally call ``Container.run_due_jobs()``.
* ``CloudTasksDispatcher`` — Cloud Run: one HTTP task per dispatch targeting
  ``POST {public_base_url}/internal/tasks/run-job`` with an OIDC token minted for
  ``settings.tasks_invoker_service_account`` and audience ``settings.push_auth_audience``.

The DB job row is the source of truth: a dispatch may be lost (reconcile re-dispatches due
jobs) or duplicated (claim is atomic), so dispatch errors are logged, never fatal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from app.core.clock import SystemClock
from app.core.config import Settings
from app.core.exceptions import ExternalServiceError
from app.domain.ports import Clock, TaskDispatcher

logger = logging.getLogger(__name__)

RUN_JOB_PATH = "/internal/tasks/run-job"
_TASK_ID_SAFE = re.compile(r"[^A-Za-z0-9_\-]")


@dataclass(frozen=True, slots=True)
class DispatchRecord:
    job_id: UUID
    delay_seconds: float
    dedupe_suffix: str | None


class InlineDispatcher:
    """In-process dispatcher for local development and tests."""

    supports_dedupe_suffix = True

    def __init__(self, *, auto_run: bool = False) -> None:
        self.auto_run = auto_run
        self.dispatched: list[DispatchRecord] = []
        self._runner: Callable[[UUID], Awaitable[Any]] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def bind_runner(self, runner: Callable[[UUID], Awaitable[Any]]) -> None:
        self._runner = runner

    async def dispatch(self, job_id: UUID, *, delay_seconds: float = 0,
                       dedupe_suffix: str | None = None) -> None:
        self.dispatched.append(DispatchRecord(job_id, float(delay_seconds), dedupe_suffix))
        if self.auto_run and self._runner is not None:
            task = asyncio.create_task(self._run_later(job_id, float(delay_seconds)))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run_later(self, job_id: UUID, delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        runner = self._runner
        if runner is None:
            return
        try:
            await runner(job_id)
        except Exception:
            logger.exception("inline job execution failed", extra={"job": str(job_id)})

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


CloudTasksClientFactory = Callable[[], Any]


class CloudTasksDispatcher:
    """Google Cloud Tasks HTTP-target dispatcher (OIDC-authenticated callback)."""

    supports_dedupe_suffix = True

    def __init__(self, settings: Settings, *, clock: Clock | None = None,
                 client_factory: CloudTasksClientFactory | None = None,
                 dispatch_deadline_seconds: int = 900) -> None:
        if not settings.tasks_invoker_service_account:
            logger.warning("ORCA_TASKS_INVOKER_SERVICE_ACCOUNT is empty; Cloud Tasks OIDC "
                           "callbacks will be rejected")
        self._settings = settings
        self._clock = clock or SystemClock()
        self._client_factory = client_factory
        self._client: Any | None = None
        self._deadline = dispatch_deadline_seconds

    def _get_client(self) -> Any:
        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                from google.cloud import tasks_v2

                self._client = tasks_v2.CloudTasksAsyncClient()
        return self._client

    @staticmethod
    def task_id(job_id: UUID, dedupe_suffix: str | None) -> str:
        """Deterministic task id. A short hash prefix spreads names across the keyspace
        (Cloud Tasks recommends against sequential task names)."""
        base = f"{job_id.hex}-{dedupe_suffix or '0'}"
        prefix = hashlib.sha256(base.encode()).hexdigest()[:8]
        return _TASK_ID_SAFE.sub("_", f"{prefix}-{base}")[:500]

    def build_task(self, job_id: UUID, *, delay_seconds: float, dedupe_suffix: str | None
                   ) -> Any:
        from google.cloud import tasks_v2
        from google.protobuf import duration_pb2, timestamp_pb2

        s = self._settings
        parent = tasks_v2.CloudTasksAsyncClient.queue_path(
            s.gcp_project_id, s.tasks_location, s.tasks_queue
        )
        name = f"{parent}/tasks/{self.task_id(job_id, dedupe_suffix)}"
        http_request = tasks_v2.HttpRequest(
            url=s.public_base_url.rstrip("/") + RUN_JOB_PATH,
            http_method=tasks_v2.HttpMethod.POST,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"job_id": str(job_id)}).encode(),
            oidc_token=tasks_v2.OidcToken(
                service_account_email=s.tasks_invoker_service_account,
                audience=s.push_auth_audience,
            ),
        )
        task = tasks_v2.Task(
            name=name, http_request=http_request,
            dispatch_deadline=duration_pb2.Duration(seconds=self._deadline),
        )
        if delay_seconds > 0:
            ts = timestamp_pb2.Timestamp()
            ts.FromDatetime(self._clock.now() + timedelta(seconds=delay_seconds))
            task.schedule_time = ts
        return task

    async def dispatch(self, job_id: UUID, *, delay_seconds: float = 0,
                       dedupe_suffix: str | None = None) -> None:
        from google.api_core import exceptions as gexc

        task = self.build_task(job_id, delay_seconds=delay_seconds, dedupe_suffix=dedupe_suffix)
        parent = task.name.rsplit("/tasks/", 1)[0]
        try:
            await self._get_client().create_task(parent=parent, task=task)
        except gexc.AlreadyExists:
            logger.info("cloud task already exists (deduplicated)", extra={"job": str(job_id)})
        except gexc.GoogleAPICallError as exc:
            raise ExternalServiceError(f"Cloud Tasks create_task failed: {exc.code}") from exc

    async def aclose(self) -> None:
        client = self._client
        transport = getattr(client, "transport", None)
        close = getattr(transport, "close", None)
        if close is not None:
            result = close()
            if asyncio.iscoroutine(result):
                await result


async def safe_dispatch(dispatcher: TaskDispatcher, job_id: UUID, *, delay_seconds: float = 0,
                        dedupe_suffix: str | None = None) -> bool:
    """Dispatch, never raising: lost dispatches are recovered by reconciliation."""
    try:
        if dedupe_suffix is not None and getattr(dispatcher, "supports_dedupe_suffix", False):
            await dispatcher.dispatch(job_id, delay_seconds=delay_seconds,
                                      dedupe_suffix=dedupe_suffix)
        else:
            await dispatcher.dispatch(job_id, delay_seconds=delay_seconds)
    except Exception as exc:
        logger.warning("job dispatch failed; reconciliation will recover",
                       extra={"job": str(job_id), "error_type": type(exc).__name__})
        return False
    return True
