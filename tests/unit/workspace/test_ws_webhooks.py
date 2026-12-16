from __future__ import annotations

import base64
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import WebhookVerificationError
from app.domain.enums import AuditAction, JobType
from app.domain.models import AuditRecord, WorkspaceEvent
from app.integrations.mock_workspace import MockWorkspace
from app.webhooks import parse_pubsub_envelope, router

T0 = datetime(2026, 12, 15, 17, tzinfo=UTC)
PUSH_SA = "pubsub-push@orca-ai-local.iam.gserviceaccount.com"


@dataclass
class Sub:
    kind: str
    external_id: str
    resource_id: str | None = "res-1"
    active: bool = True
    last_message_number: int | None = None


@dataclass
class Job:
    id: uuid.UUID
    job_type: JobType
    key: str
    payload: dict[str, Any]


@dataclass
class Store:
    subs: dict[str, Sub] = field(default_factory=dict)
    jobs: dict[str, Job] = field(default_factory=dict)
    commits: int = 0


class FakeSubs:
    def __init__(self, store: Store) -> None:
        self.s = store

    async def get_by_external_id(self, external_id: str) -> Sub | None:
        return self.s.subs.get(external_id)

    async def record_message_number(self, external_id: str, number: int) -> bool:
        sub = self.s.subs[external_id]
        if sub.last_message_number is not None and number <= sub.last_message_number:
            return False
        sub.last_message_number = number
        return True


class FakeJobs:
    def __init__(self, store: Store) -> None:
        self.s = store

    async def enqueue(self, job_type: JobType, idempotency_key: str, *,
                      payload: dict[str, Any] | None = None, **_: Any) -> tuple[Job, bool]:
        if idempotency_key in self.s.jobs:
            return self.s.jobs[idempotency_key], False
        job = Job(uuid.uuid4(), job_type, idempotency_key, payload or {})
        self.s.jobs[idempotency_key] = job
        return job, True


class FakeUow:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.subscriptions = FakeSubs(store)
        self.jobs = FakeJobs(store)

    async def __aenter__(self) -> FakeUow:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self.store.commits += 1

    async def rollback(self) -> None:
        return None


class FakeVerifier:
    def __init__(self) -> None:
        self.oidc_calls: list[Sequence[str]] = []

    async def verify_google_oidc(self, authorization_header: str | None, *,
                                 allowed_service_accounts: Sequence[str]) -> str:
        self.oidc_calls.append(allowed_service_accounts)
        if authorization_header != "Bearer good-oidc":
            raise WebhookVerificationError("bad token")
        return PUSH_SA

    async def verify_calendar_channel_token(self, token: str | None) -> None:
        if token != "chan-secret":
            raise WebhookVerificationError("bad channel token")

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        raise NotImplementedError


class FakeAudit:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def record(self, record: AuditRecord) -> None:
        self.records.append(record)


class FakeDispatcher:
    def __init__(self) -> None:
        self.dispatched: list[uuid.UUID] = []

    async def dispatch(self, job_id: uuid.UUID, *, delay_seconds: float = 0) -> None:
        self.dispatched.append(job_id)


@dataclass
class FakeContainer:
    settings: Settings
    clock: FrozenClock
    store: Store
    audit: FakeAudit
    dispatcher: FakeDispatcher
    request_verifier: FakeVerifier

    def uow_factory(self) -> FakeUow:
        return FakeUow(self.store)


@pytest.fixture
def container() -> FakeContainer:
    store = Store(subs={"ch-1": Sub(kind="CALENDAR_WATCH", external_id="ch-1"),
                        "sub-x": Sub(kind="MEET_EVENTS", external_id="sub-x")})
    return FakeContainer(
        settings=Settings(pubsub_push_service_account=PUSH_SA),
        clock=FrozenClock(T0), store=store, audit=FakeAudit(), dispatcher=FakeDispatcher(),
        request_verifier=FakeVerifier())


@pytest.fixture
async def client(container: FakeContainer) -> Any:
    app = FastAPI()
    app.include_router(router)
    app.state.container = container
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def cal_headers(n: int, state: str = "exists", token: str = "chan-secret",  # noqa: S107
                channel: str = "ch-1", resource: str = "res-1") -> dict[str, str]:
    return {"X-Goog-Channel-ID": channel, "X-Goog-Channel-Token": token,
            "X-Goog-Channel-Expiration": "Tue, 22 Dec 2026 17:00:00 GMT",
            "X-Goog-Resource-ID": resource, "X-Goog-Resource-State": state,
            "X-Goog-Resource-URI": "https://www.googleapis.com/calendar/v3/calendars/primary/"
                                   "events?alt=json",
            "X-Goog-Message-Number": str(n)}


def rejected(c: FakeContainer) -> list[str]:
    return [r.details["reason"] for r in c.audit.records
            if r.action == AuditAction.WEBHOOK_REJECTED]


# ------------------------------------------------------------------ calendar
async def test_calendar_push_enqueues_and_dispatches(client: Any, container: FakeContainer
                                                     ) -> None:
    r = await client.post("/webhooks/calendar", headers=cal_headers(5))
    assert r.status_code == 204
    job = container.store.jobs["calendar-sync:push:ch-1:5"]
    assert job.job_type == JobType.CALENDAR_SYNC
    assert container.dispatcher.dispatched == [job.id]


async def test_calendar_sync_handshake_ignored(client: Any, container: FakeContainer) -> None:
    r = await client.post("/webhooks/calendar", headers=cal_headers(1, state="sync"))
    assert r.status_code == 204
    assert container.store.jobs == {}
    assert container.store.subs["ch-1"].last_message_number == 1


async def test_calendar_replay_guard(client: Any, container: FakeContainer) -> None:
    assert (await client.post("/webhooks/calendar", headers=cal_headers(7))).status_code == 204
    assert (await client.post("/webhooks/calendar", headers=cal_headers(7))).status_code == 204
    assert (await client.post("/webhooks/calendar", headers=cal_headers(6))).status_code == 204
    assert list(container.store.jobs) == ["calendar-sync:push:ch-1:7"]
    assert len(container.dispatcher.dispatched) == 1


async def test_calendar_bad_token_401_audited(client: Any, container: FakeContainer) -> None:
    r = await client.post("/webhooks/calendar", headers=cal_headers(2, token="wrong"))
    assert r.status_code == 401
    assert rejected(container) == ["invalid_channel_token"]
    assert container.store.jobs == {}


async def test_calendar_missing_token_401(client: Any, container: FakeContainer) -> None:
    h = cal_headers(2)
    h.pop("X-Goog-Channel-Token")
    assert (await client.post("/webhooks/calendar", headers=h)).status_code == 401


@pytest.mark.parametrize(("channel", "resource"), [("ch-unknown", "res-1"),
                                                   ("sub-x", "res-1"),
                                                   ("ch-1", "res-OTHER")])
async def test_calendar_unknown_channel_or_resource(client: Any, container: FakeContainer,
                                                    channel: str, resource: str) -> None:
    r = await client.post("/webhooks/calendar",
                          headers=cal_headers(3, channel=channel, resource=resource))
    assert r.status_code == 204
    assert container.store.jobs == {}
    assert len(rejected(container)) == 1


async def test_calendar_inactive_channel(client: Any, container: FakeContainer) -> None:
    container.store.subs["ch-1"].active = False
    await client.post("/webhooks/calendar", headers=cal_headers(3))
    assert container.store.jobs == {}


async def test_calendar_malformed_headers_400(client: Any, container: FakeContainer) -> None:
    h = cal_headers(3)
    h["X-Goog-Message-Number"] = "abc"
    assert (await client.post("/webhooks/calendar", headers=h)).status_code == 400
    assert rejected(container) == ["malformed_headers"]


# ------------------------------------------------------------------ workspace events
def envelope(**attr_over: str | None) -> dict[str, Any]:
    attrs: dict[str, str | None] = {
        "ce-id": "ce-123", "ce-type": "google.workspace.meet.transcript.v2.fileGenerated",
        "ce-subject": "//meet.googleapis.com/spaces/S1", "ce-time": "2026-12-15T16:40:00Z",
        "ce-source": "//workspaceevents.googleapis.com/subscriptions/sub-1",
        "ce-specversion": "1.0", "ce-datacontenttype": "application/json"}
    attrs.update(attr_over)
    data = base64.b64encode(json.dumps(
        {"transcript": {"name": "conferenceRecords/c1/transcripts/t1"}}).encode()).decode()
    return {"message": {"attributes": {k: v for k, v in attrs.items() if v is not None},
                        "data": data, "messageId": "1234567890",
                        "publishTime": "2026-12-15T16:40:01Z"},
            "subscription": "projects/orca-ai-local/subscriptions/orca-ai-events-push"}


AUTH = {"Authorization": "Bearer good-oidc"}


async def test_workspace_event_enqueued(client: Any, container: FakeContainer) -> None:
    r = await client.post("/webhooks/workspace-events", json=envelope(), headers=AUTH)
    assert r.status_code == 204
    job = container.store.jobs["meet-event:ce-123"]
    assert job.job_type == JobType.HANDLE_MEET_EVENT
    ev = WorkspaceEvent.model_validate(job.payload)
    assert ev.event_type == "google.workspace.meet.transcript.v2.fileGenerated"
    assert ev.payload == {"transcript": {"name": "conferenceRecords/c1/transcripts/t1"}}
    assert ev.time == datetime(2026, 12, 15, 16, 40, tzinfo=UTC)
    assert ev.pubsub_message_id == "1234567890"
    assert container.dispatcher.dispatched == [job.id]
    assert container.request_verifier.oidc_calls == [[PUSH_SA]]


async def test_workspace_event_duplicate_delivery(client: Any, container: FakeContainer
                                                  ) -> None:
    for _ in range(3):
        r = await client.post("/webhooks/workspace-events", json=envelope(), headers=AUTH)
        assert r.status_code == 204
    assert len(container.store.jobs) == 1
    assert len(container.dispatcher.dispatched) == 1


async def test_workspace_event_bad_oidc(client: Any, container: FakeContainer) -> None:
    r = await client.post("/webhooks/workspace-events", json=envelope(),
                          headers={"Authorization": "Bearer forged"})
    assert r.status_code == 401
    assert rejected(container) == ["invalid_oidc_token"]
    r = await client.post("/webhooks/workspace-events", json=envelope())
    assert r.status_code == 401
    assert container.store.jobs == {}


async def test_workspace_event_not_json_or_not_envelope_400(client: Any,
                                                            container: FakeContainer) -> None:
    r = await client.post("/webhooks/workspace-events", content=b"{nope", headers=AUTH)
    assert r.status_code == 400
    r = await client.post("/webhooks/workspace-events", json={"hello": 1}, headers=AUTH)
    assert r.status_code == 400
    assert rejected(container) == ["invalid_json", "not_a_pubsub_envelope"]


@pytest.mark.parametrize("env", [
    envelope(**{"ce-id": None}),
    envelope(**{"ce-type": None}),
    {"message": {"attributes": {"ce-id": "a", "ce-type": "t"}, "data": "!!notbase64!!"}},
    {"message": {"attributes": {"ce-id": "a", "ce-type": "t"},
                 "data": base64.b64encode(b"[1,2]").decode()}},
])
async def test_workspace_event_unparseable_is_acked(client: Any, container: FakeContainer,
                                                    env: dict[str, Any]) -> None:
    r = await client.post("/webhooks/workspace-events", json=env, headers=AUTH)
    assert r.status_code == 204  # ACK so Pub/Sub does not redeliver forever
    assert container.store.jobs == {}
    assert rejected(container) == ["unparseable_cloudevent"]


async def test_mock_workspace_envelope_roundtrip(container: FakeContainer) -> None:
    ws = MockWorkspace(clock=container.clock)
    ev = ws.add_event(start=T0)
    sub = await ws.create_subscription(
        f"//meet.googleapis.com/{ws.space_for_code(ev.meeting_code or '')}", (), "t")
    rec = ws.start_conference(ev.event_id)
    published = ws.published_events[-1]
    parsed = parse_pubsub_envelope(ws.pubsub_envelope(published))
    assert parsed == published
    assert parsed.payload == {"conferenceRecord": {"name": rec.name}}
    assert parsed.source == f"//workspaceevents.googleapis.com/{sub.name}"


async def test_audit_failure_does_not_500(client: Any, container: FakeContainer) -> None:
    async def boom(record: AuditRecord) -> None:
        raise RuntimeError("db down")

    container.audit.record = boom  # type: ignore[method-assign]
    r = await client.post("/webhooks/calendar", headers=cal_headers(2, token="bad"))
    assert r.status_code == 401


@pytest.mark.parametrize("ce_time", ["2026-12-01T00:00:00Z", "2026-12-15T18:00:00Z"])
async def test_workspace_event_stale_or_future_acked_not_enqueued(
        client: Any, container: FakeContainer, ce_time: str) -> None:
    r = await client.post("/webhooks/workspace-events", json=envelope(**{"ce-time": ce_time}),
                          headers=AUTH)
    assert r.status_code == 204
    assert container.store.jobs == {}
    assert rejected(container) == ["stale_or_future_event"]


async def test_stale_publish_time_rejected(client: Any, container: FakeContainer) -> None:
    env = envelope()
    env["message"]["publishTime"] = "2026-11-01T00:00:00Z"
    assert (await client.post("/webhooks/workspace-events", json=env,
                              headers=AUTH)).status_code == 204
    assert container.store.jobs == {}


async def test_info_logging_does_not_crash_handlers(client: Any, container: FakeContainer,
                                                    caplog: pytest.LogCaptureFixture) -> None:
    """Regression (lead F1): reserved LogRecord keys in ``extra`` raised KeyError -> 500."""
    caplog.set_level(logging.DEBUG)
    assert (await client.post("/webhooks/calendar", headers=cal_headers(9))).status_code == 204
    assert (await client.post("/webhooks/workspace-events", json=envelope(),
                              headers=AUTH)).status_code == 204
    assert (await client.post("/webhooks/calendar", headers=cal_headers(1, state="sync",
                                                                         channel="ch-1"))
            ).status_code == 204
