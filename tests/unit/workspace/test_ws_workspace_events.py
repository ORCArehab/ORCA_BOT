from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.core.exceptions import AuthorizationError, GoogleAPIError, ModeViolation
from app.domain.enums import OperatingMode
from app.domain.modes import capabilities_for
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_meet.workspace_events import (
    EVENTS_BASE,
    MEET_EVENT_TYPES,
    GoogleWorkspaceEventsClient,
)

from .conftest import SleepRecorder

TARGET = "//meet.googleapis.com/spaces/S1"
TOPIC = "projects/orca-ai-local/topics/orca-ai-workspace-events"
SUB = {"name": "subscriptions/sub-1", "targetResource": TARGET,
       "eventTypes": list(MEET_EVENT_TYPES), "state": "ACTIVE",
       "expireTime": "2026-12-21T17:00:00Z"}


def client(api: GoogleApiClient, mode: OperatingMode | None = OperatingMode.PRODUCTION
           ) -> GoogleWorkspaceEventsClient:
    return GoogleWorkspaceEventsClient(
        api, capabilities=capabilities_for(mode) if mode else None, sleep=SleepRecorder())


@respx.mock
async def test_create_done_operation(api: GoogleApiClient) -> None:
    route = respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"name": "operations/op1", "done": True,
                   "response": {"@type": "type.googleapis.com/google.apps.events.subscriptions"
                                         ".v1.Subscription", **SUB}}))
    sub = await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)
    assert sub.name == "subscriptions/sub-1"
    assert sub.expire_time == datetime(2026, 12, 21, 17, tzinfo=UTC)
    body = json.loads(route.calls.last.request.content)
    assert body == {"targetResource": TARGET, "eventTypes": list(MEET_EVENT_TYPES),
                    "notificationEndpoint": {"pubsubTopic": TOPIC},
                    "payloadOptions": {"includeResource": False}}


@respx.mock
async def test_create_polls_unfinished_operation(api: GoogleApiClient) -> None:
    respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"name": "operations/op2", "done": False}))
    poll = respx.get(f"{EVENTS_BASE}/operations/op2").mock(side_effect=[
        httpx.Response(200, json={"name": "operations/op2", "done": False}),
        httpx.Response(200, json={"name": "operations/op2", "done": True, "response": SUB})])
    sub = await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)
    assert sub.name == "subscriptions/sub-1"
    assert poll.call_count == 2


@respx.mock
async def test_create_409_looks_up_existing(api: GoogleApiClient) -> None:
    respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        409, json={"error": {"code": 409, "status": "ALREADY_EXISTS"}}))
    lst = respx.get(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"subscriptions": [
            {**SUB, "name": "subscriptions/other", "targetResource": "//meet.googleapis.com/x"},
            SUB]}))
    sub = await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)
    assert sub.name == "subscriptions/sub-1"
    assert lst.calls.last.request.url.params["filter"] == (
        f'event_types:"{MEET_EVENT_TYPES[0]}" AND target_resource="{TARGET}"')


@respx.mock
async def test_create_operation_error_already_exists(api: GoogleApiClient) -> None:
    respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"name": "operations/op3", "done": True,
                   "error": {"code": 6, "message": "exists"}}))
    respx.get(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"subscriptions": [SUB]}))
    assert (await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)).name == \
        "subscriptions/sub-1"


@respx.mock
async def test_create_operation_permission_denied(api: GoogleApiClient) -> None:
    respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(
        200, json={"name": "operations/op4", "done": True, "error": {"code": 7}}))
    with pytest.raises(AuthorizationError):
        await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)


@respx.mock
async def test_create_409_but_not_found(api: GoogleApiClient) -> None:
    respx.post(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(409))
    respx.get(f"{EVENTS_BASE}/subscriptions").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(GoogleAPIError):
        await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)


async def test_create_validates_inputs(api: GoogleApiClient) -> None:
    with pytest.raises(ValueError, match="Meet space"):
        await client(api).create_subscription("//chat.googleapis.com/spaces/X",
                                              MEET_EVENT_TYPES, TOPIC)
    with pytest.raises(ValueError, match="pubsub_topic"):
        await client(api).create_subscription(TARGET, MEET_EVENT_TYPES, "my-topic")


@respx.mock
async def test_renew_patches_ttl_zero(api: GoogleApiClient) -> None:
    route = respx.patch(f"{EVENTS_BASE}/subscriptions/sub-1").mock(return_value=httpx.Response(
        200, json={"name": "operations/op5", "done": True, "response": SUB}))
    sub = await client(api).renew_subscription("subscriptions/sub-1")
    assert sub.name == "subscriptions/sub-1"
    req = route.calls.last.request
    assert req.url.params["updateMask"] == "ttl"
    assert json.loads(req.content) == {"ttl": "0s"}


@respx.mock
async def test_renew_without_response_gets_subscription(api: GoogleApiClient) -> None:
    respx.patch(f"{EVENTS_BASE}/subscriptions/sub-1").mock(return_value=httpx.Response(
        200, json={"name": "operations/op6", "done": True}))
    respx.get(f"{EVENTS_BASE}/subscriptions/sub-1").mock(return_value=httpx.Response(
        200, json=SUB))
    assert (await client(api).renew_subscription("subscriptions/sub-1")).state == "ACTIVE"


@respx.mock
async def test_delete_ignores_404(api: GoogleApiClient) -> None:
    route = respx.delete(f"{EVENTS_BASE}/subscriptions/sub-1").mock(
        side_effect=[httpx.Response(200, json={"name": "operations/x"}), httpx.Response(404)])
    c = client(api, OperatingMode.READ_ONLY)  # deletion allowed in every real mode
    await c.delete_subscription("subscriptions/sub-1")
    await c.delete_subscription("subscriptions/sub-1")
    assert route.call_count == 2
    with pytest.raises(ValueError, match="subscription name"):
        await c.delete_subscription("subscriptions/../x")


async def test_guard_when_subscriptions_forbidden(api: GoogleApiClient) -> None:
    # No real mode forbids subscriptions today; verify the guard with a synthetic matrix.
    from dataclasses import replace

    caps = replace(capabilities_for(OperatingMode.READ_ONLY), create_subscriptions=False)
    c = GoogleWorkspaceEventsClient(api, capabilities=caps)
    with pytest.raises(ModeViolation):
        await c.create_subscription(TARGET, MEET_EVENT_TYPES, TOPIC)
    with pytest.raises(ModeViolation):
        await c.renew_subscription("subscriptions/sub-1")
