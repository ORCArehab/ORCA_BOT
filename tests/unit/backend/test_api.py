from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import principal_dependency
from app.core.exceptions import NotFoundError, RateLimited
from app.domain.enums import JobType, MeetingState, Role
from app.domain.models import ParsedMeetEvent, Principal
from app.main import create_app
from tests.unit.backend.conftest import ATTENDEE, ORGANIZER, OUTSIDER, T0, Env, make_event

S = MeetingState


class Auth:
    principal: Principal | None = None


@pytest.fixture
async def api(env: Env) -> AsyncIterator[tuple[httpx.AsyncClient, Env, type[Auth], FastAPI]]:
    app = create_app(env.settings, env.container)

    async def fake_principal() -> Principal:
        if Auth.principal is None:
            from app.core.exceptions import AuthenticationError

            raise AuthenticationError("no credentials")
        return Auth.principal

    app.dependency_overrides[principal_dependency] = fake_principal

    @app.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail: password=hunter2")

    @app.get("/_test/rate")
    async def rate() -> None:
        raise RateLimited("slow down", retry_after_seconds=42)

    @app.get("/_test/notfound")
    async def nf() -> None:
        raise NotFoundError("thing not found")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        Auth.principal = None
        yield client, env, Auth, app


async def _pending_meeting(env: Env) -> Any:
    env.calendar.events.append(make_event())
    await env.enqueue(JobType.CALENDAR_SYNC, "s1")
    await env.drain()
    iid = env.store.by_event("evt1")["id"]
    env.meet.records["conferenceRecords/C1"] = __import__(
        "app.domain.models", fromlist=["ConferenceRecord"]).ConferenceRecord(
        name="conferenceRecords/C1", space_name="spaces/SPACE1",
        start_time=T0 + timedelta(hours=2))
    parsed = ParsedMeetEvent(kind="TRANSCRIPT_FILE_GENERATED", event_id="ce1",
                             space_name="spaces/SPACE1",
                             conference_record_name="conferenceRecords/C1",
                             transcript_name="conferenceRecords/C1/transcripts/T1")
    await env.enqueue(JobType.HANDLE_MEET_EVENT, "me1",
                      payload={"parsed": parsed.model_dump(mode="json")})
    await env.drain()
    assert env.store.instance(iid)["state"] == S.PENDING_REVIEW
    return iid


async def test_health_and_ready(api: Any) -> None:
    client, *_ = api
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    r = await client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["checks"]["database"] == "skipped"


async def test_request_id_propagation_and_error_format(api: Any) -> None:
    client, *_ = api
    r = await client.get("/_test/notfound", headers={"X-Request-ID": "req-123"})
    assert r.status_code == 404
    assert r.headers["X-Request-ID"] == "req-123"
    assert r.json() == {"error": {"code": "NOT_FOUND", "message": "thing not found",
                                  "request_id": "req-123"}}
    r = await client.get("/_test/boom")
    assert r.status_code == 500
    body = r.json()["error"]
    assert body["code"] == "INTERNAL_ERROR"
    assert "hunter2" not in r.text
    assert body["request_id"] == r.headers["X-Request-ID"]
    r = await client.get("/_test/rate")
    assert r.status_code == 502
    assert r.headers["Retry-After"] == "42"
    r = await client.get("/no-such-route")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"
    # unsafe request ids are replaced
    r = await client.get("/healthz", headers={"X-Request-ID": "bad id\n<script>"})
    assert r.headers["X-Request-ID"] != "bad id\n<script>"


async def test_cloud_trace_header_used_as_request_id(api: Any) -> None:
    client, *_ = api
    trace = "105445aa7843bc8bf206b12000100000"
    r = await client.get("/healthz", headers={"X-Cloud-Trace-Context": f"{trace}/1;o=1"})
    assert r.headers["X-Request-ID"] == trace


async def test_internal_endpoints_require_oidc(api: Any) -> None:
    client, _env, *_ = api
    r = await client.post("/internal/scheduler/reconcile")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "WEBHOOK_VERIFICATION_FAILED"
    r = await client.post("/internal/tasks/run-job", json={"job_id": str(T0.timestamp())},
                          headers={"Authorization": "Bearer good"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_run_job_and_scheduler_endpoints(api: Any) -> None:
    client, env, *_ = api
    env.settings.tasks_invoker_service_account = "tasks@p.iam.gserviceaccount.com"
    env.settings.scheduler_service_account = "sched@p.iam.gserviceaccount.com"
    h = {"Authorization": "Bearer good"}
    job = await env.enqueue(JobType.CALENDAR_SYNC, "api-sync")
    r = await client.post("/internal/tasks/run-job", json={"job_id": str(job.id)}, headers=h)
    assert r.status_code == 200
    assert r.json()["outcome"] == "SUCCEEDED"
    assert env.verifier.calls[-1][1] == ("tasks@p.iam.gserviceaccount.com",)
    r = await client.post("/internal/tasks/run-job", json={"job_id": str(job.id)}, headers=h)
    assert r.json()["outcome"] == "NOT_CLAIMED"

    r = await client.post("/internal/scheduler/reconcile", headers=h)
    assert r.status_code == 200
    assert "jobs_redispatched" in r.json()["stats"]
    assert env.verifier.calls[-1][1] == ("sched@p.iam.gserviceaccount.com",)
    r1 = await client.post("/internal/scheduler/renew-subscriptions", headers=h)
    r2 = await client.post("/internal/scheduler/renew-subscriptions", headers=h)
    assert r1.json()["created"] is True
    assert r2.json()["created"] is False
    r = await client.post("/internal/scheduler/retention", headers=h)
    assert r.status_code == 200


async def test_meeting_reads_enforce_access_with_404(api: Any) -> None:
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.status_code == 401

    auth.principal = Principal(email=OUTSIDER)
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.status_code == 404
    r = await client.get("/api/v1/meetings")
    assert r.json() == {"items": []}
    assert env.audit_logger.records[-1].action == "ACCESS_DENIED"

    auth.principal = Principal(email=ATTENDEE)
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.status_code == 200
    assert r.json()["state"] == "PENDING_REVIEW"
    assert [m["id"] for m in (await client.get("/api/v1/meetings")).json()["items"]] == [str(iid)]
    # pending (unapproved) summary hidden from non-approvers
    r = await client.get(f"/api/v1/meetings/{iid}/summary")
    assert r.status_code == 404
    # attendee can view but not approve → 403
    r = await client.post(f"/api/v1/meetings/{iid}/summary/approve")
    assert r.status_code == 403

    auth.principal = Principal(email=ORGANIZER)
    r = await client.get(f"/api/v1/meetings/{iid}/summary")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "PENDING_REVIEW"
    assert body["revision"] == 1
    assert "SUMMARY_VIEWED" in env.store.audit_actions(iid)


async def test_approve_flow_with_stale_guard(api: Any) -> None:
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    auth.principal = Principal(email=ORGANIZER)
    r = await client.post(f"/api/v1/meetings/{iid}/summary/approve",
                          json={"summary_id": "00000000-0000-0000-0000-000000000000"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CONCURRENCY_CONFLICT"
    r = await client.post(f"/api/v1/meetings/{iid}/summary/approve")
    assert r.status_code == 200
    assert r.json()["meeting"]["state"] == "DISTRIBUTING"
    r = await client.post(f"/api/v1/meetings/{iid}/summary/approve")
    assert r.status_code == 409  # already approved
    await env.drain()
    assert env.store.instance(iid)["state"] == S.COMPLETED
    auth.principal = Principal(email=ATTENDEE)
    r = await client.get(f"/api/v1/meetings/{iid}/summary")
    assert r.status_code == 200
    assert r.json()["status"] == "APPROVED"


async def test_reject_flow(api: Any) -> None:
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    auth.principal = Principal(email="admin.lee@orcarehab.com", roles=frozenset({Role.ADMIN}))
    r = await client.post(f"/api/v1/meetings/{iid}/summary/reject",
                          json={"reason": "Inaccurate action items"})
    assert r.status_code == 200
    assert r.json()["meeting"]["state"] == "SKIPPED"
    assert r.json()["meeting"]["skip_reason"] == "SUMMARY_REJECTED"
    assert "SUMMARY_REJECTED" in env.store.audit_actions(iid)
    r = await client.post(f"/api/v1/meetings/{iid}/summary/reject",
                          json={"reason": "x" * 501})
    assert r.status_code == 422


async def test_retry_requires_operator_role(api: Any) -> None:
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    auth.principal = Principal(email=ORGANIZER)
    r = await client.post(f"/api/v1/meetings/{iid}/retry")
    assert r.status_code == 403
    auth.principal = Principal(email="it.ops@orcarehab.com", roles=frozenset({Role.IT}))
    r = await client.post(f"/api/v1/meetings/{iid}/retry")
    assert r.status_code == 409  # not FAILED
    r = await client.post("/api/v1/meetings/00000000-0000-0000-0000-000000000001/retry")
    assert r.status_code == 404


async def test_create_app_lifespan_builds_and_closes_container(monkeypatch: Any,
                                                               env: Env) -> None:
    import app.main as main

    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    env.container.aclose = aclose  # type: ignore[method-assign]
    monkeypatch.setattr(main, "build_container", lambda settings: env.container)
    app = main.create_app(env.settings)
    async with app.router.lifespan_context(app):
        assert app.state.container is env.container
    assert closed == [True]


def test_strict_environment_requires_external_routers(monkeypatch: Any) -> None:
    import app.main as main
    import app.security.config_guard as guard
    from app.core.exceptions import ConfigurationError
    from tests.unit.backend.conftest import make_settings

    monkeypatch.setattr(guard, "enforce_runtime_security", lambda settings: [])
    monkeypatch.setattr(main, "EXTERNAL_ROUTERS", (("app.does_not_exist", "router"),))
    s = make_settings(environment="staging", mode="READ_ONLY")
    with pytest.raises(ConfigurationError):
        main.create_app(s, container=None)
    # local/test: tolerated
    app = main.create_app(make_settings())
    assert app.state.external_routers == []


async def test_operator_manage_without_content_access(api: Any) -> None:
    """IT holds MANAGE (status/retry) but not VIEW_SUMMARY: status 200, content 403."""
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    auth.principal = Principal(email="it.ops@orcarehab.com", roles=frozenset({Role.IT}))
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.status_code == 200
    assert [m["id"] for m in (await client.get("/api/v1/meetings")).json()["items"]] == [str(iid)]
    r = await client.get(f"/api/v1/meetings/{iid}/summary")
    assert r.status_code == 403
    r = await client.post(f"/api/v1/meetings/{iid}/summary/approve")
    assert r.status_code == 403
    # no relationship at all → 404 even with a role that is not an operator role
    auth.principal = Principal(email=OUTSIDER, roles=frozenset({Role.HR}))
    assert (await client.get(f"/api/v1/meetings/{iid}")).status_code == 404


def test_create_app_runs_security_config_guard(monkeypatch: Any) -> None:
    import app.main as main
    import app.security.config_guard as guard
    from tests.unit.backend.conftest import make_settings

    seen: list[Any] = []
    monkeypatch.setattr(guard, "enforce_runtime_security", lambda settings: seen.append(settings))
    s = make_settings()
    main.create_app(s)
    assert seen == [s]


def test_build_container_passes_directory_override_to_security(monkeypatch: Any) -> None:
    import types

    import app.security.factory as sec_factory
    from app.container import build_container
    from tests.unit.backend.conftest import make_settings

    seen: dict[str, Any] = {}

    def fake_build_security(settings: Any, *, uow_factory: Any, clock: Any, http: Any,
                            directory: Any = None) -> Any:
        seen["directory"] = directory
        return types.SimpleNamespace(secrets=1, directory=directory, policy=2, audit=3,
                                     redactor=4, request_verifier=5)

    monkeypatch.setattr(sec_factory, "build_security", fake_build_security)
    marker = object()
    others = {n: object() for n in (
        "google_credentials", "calendar", "meet", "docs", "workspace_events", "transcripts",
        "mock_workspace", "analyzer", "email", "chat", "distributor", "organizer_notifier")}
    c = build_container(make_settings(), uow_factory=object(), directory=marker,
                        http=httpx.AsyncClient(), **others)
    assert seen["directory"] is marker
    assert c.directory is marker


async def test_manage_only_principal_sees_restricted_title(api: Any) -> None:
    client, env, auth, _ = api
    iid = await _pending_meeting(env)
    auth.principal = Principal(email="it.ops@orcarehab.com", roles=frozenset({Role.IT}))
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.json()["title"] == "[restricted]"
    items = (await client.get("/api/v1/meetings")).json()["items"]
    assert items[0]["title"] == "[restricted]"
    auth.principal = Principal(email=ATTENDEE)
    r = await client.get(f"/api/v1/meetings/{iid}")
    assert r.json()["title"] == "Synthetic pilot sync"
