"""POST /chat/events (bearer verification, minimal Phase 1 handling) + intent parsing."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.chat_app import router
from app.core.clock import FrozenClock
from app.core.exceptions import WebhookVerificationError
from app.notifications.chat_commands import (
    NOT_AVAILABLE,
    ChatRequestContext,
    Intent,
    default_registry,
    parse_intent,
)

GOOD = "Bearer good-token"


class FakeVerifier:
    def __init__(self) -> None:
        self.seen: list[str | None] = []

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        self.seen.append(authorization_header)
        if authorization_header != GOOD:
            raise WebhookVerificationError("bad chat token")


class ExplodingStore:
    """Any attempt to touch org data in Phase 1 fails the test."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"chat endpoint must not access {name} in Phase 1")


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.container = SimpleNamespace(
        request_verifier=FakeVerifier(),
        clock=FrozenClock(datetime(2026, 12, 16, 12, tzinfo=UTC)),
        uow_factory=ExplodingStore(), distributor=ExplodingStore(),
    )
    return TestClient(app)


def message_event(text: str) -> dict[str, object]:
    return {"type": "MESSAGE", "eventTime": "2026-12-16T12:00:00Z",
            "space": {"name": "spaces/AAAA", "spaceType": "DIRECT_MESSAGE"},
            "user": {"name": "users/123", "email": "alex.rivera@orcarehab.com",
                     "type": "HUMAN"},
            "message": {"name": "spaces/AAAA/messages/1", "text": text, "argumentText": text}}


@pytest.mark.parametrize("auth", [None, "Bearer forged", "Basic abc"])
def test_rejects_unverified(client: TestClient, auth: str | None) -> None:
    headers = {"Authorization": auth} if auth else {}
    r = client.post("/chat/events", json=message_event("hi"), headers=headers)
    assert r.status_code == 401
    assert "text" not in r.json()


def test_added_to_space(client: TestClient) -> None:
    r = client.post("/chat/events", json={"type": "ADDED_TO_SPACE",
                                          "space": {"name": "spaces/A", "spaceType": "SPACE"},
                                          "user": {"name": "users/1"}},
                    headers={"Authorization": GOOD})
    assert r.status_code == 200
    assert "ORCA AI" in r.json()["text"]


def test_removed_from_space(client: TestClient) -> None:
    r = client.post("/chat/events", json={"type": "REMOVED_FROM_SPACE",
                                          "space": {"name": "spaces/A"}},
                    headers={"Authorization": GOOD})
    assert r.status_code == 200
    assert r.json() == {}


@pytest.mark.parametrize("text", ["What are my action items?", "Summarize yesterday's meeting.",
                                  "What decisions were made last week?"])
def test_message_not_yet_available(client: TestClient, text: str) -> None:
    r = client.post("/chat/events", json=message_event(text), headers={"Authorization": GOOD})
    assert r.status_code == 200
    assert r.json() == {"text": NOT_AVAILABLE}


def test_addon_event_format(client: TestClient) -> None:
    event = {"commonEventObject": {"hostApp": "CHAT"},
             "chat": {"user": {"name": "users/1", "email": "alex.rivera@orcarehab.com"},
                      "messagePayload": {"space": {"name": "spaces/A"},
                                         "message": {"text": "what are my action items"}}}}
    r = client.post("/chat/events", json=event, headers={"Authorization": GOOD})
    msg = r.json()["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]
    assert msg["text"] == NOT_AVAILABLE


def test_invalid_and_oversized_body(client: TestClient) -> None:
    h = {"Authorization": GOOD, "Content-Type": "application/json"}
    assert client.post("/chat/events", content=b"not json", headers=h).status_code == 400
    assert client.post("/chat/events", content=b"[1]", headers=h).status_code == 400
    big = b'{"type":"MESSAGE","x":"' + b"a" * 300_000 + b'"}'
    assert client.post("/chat/events", content=big, headers=h).status_code == 413


def test_parse_intents() -> None:
    today = date(2026, 12, 16)  # Wednesday
    assert parse_intent("What are my action items?", today=today).intent == Intent.MY_ACTION_ITEMS
    s = parse_intent("Summarize yesterday's meeting.", today=today)
    assert s.intent == Intent.SUMMARIZE_MEETING
    assert s.period is not None
    assert s.period.start == date(2026, 12, 15)
    d = parse_intent("@ORCA AI What decisions were made last week?", today=today)
    assert d.intent == Intent.DECISIONS_IN_PERIOD
    assert d.period is not None
    assert (d.period.start, d.period.end) == (date(2026, 12, 7), date(2026, 12, 13))
    assert parse_intent("help", today=today).intent == Intent.HELP
    assert parse_intent("", today=today).intent == Intent.HELP
    assert parse_intent("what's the weather", today=today).intent == Intent.UNKNOWN


async def test_registry_requires_identity() -> None:
    reg = default_registry()
    ctx = ChatRequestContext(user_email=None, user_name=None, space_name=None, space_type=None,
                             today=date(2026, 12, 16))
    reply = await reg.dispatch("what are my action items", ctx)
    assert "couldn't verify" in reply.text
