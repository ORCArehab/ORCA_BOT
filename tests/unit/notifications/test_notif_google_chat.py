"""Google Chat adapter against a respx-mocked Chat API (app auth; no network)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from app.core.exceptions import DeliveryError, ModeViolation, PermanentDeliveryError, RateLimited
from app.domain.models import ChatMessage
from app.integrations.google_chat.sender import (
    CHAT_API,
    DirectoryMemberEmailResolver,
    GoogleChatSender,
    MembershipUnverifiable,
    request_id_for,
)

SPACE = "spaces/AAAAokspace"
MSG_URL = f"{CHAT_API}/{SPACE}/messages"
MEMBERS_URL = f"{CHAT_API}/{SPACE}/members"


class FakeToken:
    def __init__(self, token: str = "chat-app-token") -> None:  # noqa: S107
        self.token = token

    async def get_access_token(self) -> str:
        return self.token


async def _no_sleep(_: float) -> None:
    return None


def chat_sender(http: httpx.AsyncClient, **kw: object) -> GoogleChatSender:
    opts: dict[str, object] = {"external_delivery": True, "delivery_enabled": True}
    opts.update(kw)
    return GoogleChatSender(http, FakeToken(), sleep=_no_sleep, **opts)  # type: ignore[arg-type]


def member(uid: str, email: str | None = None, *, type_: str = "HUMAN",
           state: str = "JOINED") -> dict[str, object]:
    user: dict[str, object] = {"name": f"users/{uid}", "displayName": f"User {uid}",
                               "type": type_}
    if email:
        user["email"] = email
    return {"name": f"{SPACE}/members/{uid}", "state": state, "role": "ROLE_MEMBER",
            "member": user}


def test_request_id_deterministic_uuid() -> None:
    a, b = request_id_for("key-1"), request_id_for("key-1")
    assert a == b
    assert a != request_id_for("key-2")
    assert len(a) == 36


async def test_post_uses_request_id_thread_and_cards(http: httpx.AsyncClient,
                                                      router: respx.MockRouter) -> None:
    route = router.post(MSG_URL).mock(return_value=httpx.Response(
        200, json={"name": f"{SPACE}/messages/abc"}))
    card = {"cardId": "recap-1", "card": {"header": {"title": "ORCA AI"}}}
    res = await chat_sender(http).post(ChatMessage(
        space=SPACE, text="hello", cards_v2=(card,), request_id="rid-1", thread_key="orca-t1"))
    assert res.provider_message_id == f"{SPACE}/messages/abc"
    req = route.calls.last.request
    assert req.url.params["requestId"] == "rid-1"
    assert req.url.params["messageReplyOption"] == "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
    assert "threadKey" not in req.url.params  # deprecated query param not used
    body = json.loads(req.content)
    assert body == {"text": "hello", "cardsV2": [card], "thread": {"threadKey": "orca-t1"}}
    assert req.headers["Authorization"] == "Bearer chat-app-token"


async def test_post_5xx_retried_safely_with_same_request_id(http: httpx.AsyncClient,
                                                            router: respx.MockRouter) -> None:
    route = router.post(MSG_URL).mock(side_effect=[
        httpx.Response(503), httpx.Response(500),
        httpx.Response(200, json={"name": f"{SPACE}/messages/x"})])
    await chat_sender(http).post(ChatMessage(space=SPACE, text="t", request_id="rid-9"))
    assert route.call_count == 3
    assert {c.request.url.params["requestId"] for c in route.calls} == {"rid-9"}


async def test_post_5xx_exhausted_is_retryable(http: httpx.AsyncClient,
                                               router: respx.MockRouter) -> None:
    router.post(MSG_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(DeliveryError) as ei:
        await chat_sender(http, max_retries=1).post(
            ChatMessage(space=SPACE, text="t", request_id="r"))
    assert ei.value.retryable


async def test_post_403_permanent(http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    router.post(MSG_URL).mock(return_value=httpx.Response(
        403, json={"error": {"status": "PERMISSION_DENIED"}}))
    with pytest.raises(PermanentDeliveryError):
        await chat_sender(http).post(ChatMessage(space=SPACE, text="t", request_id="r"))


@pytest.mark.parametrize("space", ["spaces/../users/me", "spaces/a b", "rooms/x", "spaces/"])
async def test_invalid_space_rejected_without_call(http: httpx.AsyncClient,
                                                   router: respx.MockRouter, space: str) -> None:
    with pytest.raises(PermanentDeliveryError):
        await chat_sender(http).post(ChatMessage(space=space, text="t", request_id="r"))
    with pytest.raises(PermanentDeliveryError):
        await chat_sender(http).list_member_emails(space)


async def test_oversized_message_rejected(http: httpx.AsyncClient,
                                          router: respx.MockRouter) -> None:
    with pytest.raises(PermanentDeliveryError):
        await chat_sender(http).post(ChatMessage(space=SPACE, text="x" * 40_000,
                                                 request_id="r"))


async def test_members_paginated_humans_only(http: httpx.AsyncClient,
                                             router: respx.MockRouter) -> None:
    route = router.get(MEMBERS_URL).mock(side_effect=[
        httpx.Response(200, json={"memberships": [member("1", "Alex.Rivera@orcarehab.com"),
                                                  member("2", "jordan.lee@orcarehab.com")],
                                  "nextPageToken": "p2"}),
        httpx.Response(200, json={"memberships": [
            member("3", "sam.patel@orcarehab.com"),
            member("4", "invited@orcarehab.com", state="INVITED"),
            member("6", "left@orcarehab.com", state="NOT_A_MEMBER"),
            member("5", "bot@orcarehab.com", type_="BOT")]}),
    ])
    emails = await chat_sender(http).list_member_emails(SPACE)
    # INVITED members are included (they will see messages once they join); NOT_A_MEMBER not.
    assert emails == frozenset({"alex.rivera@orcarehab.com", "jordan.lee@orcarehab.com",
                                "sam.patel@orcarehab.com", "invited@orcarehab.com"})
    first, second = (c.request.url.params for c in route.calls)
    assert first["filter"] == 'member.type = "HUMAN"'
    assert first["pageSize"] == "1000"
    assert first["showGroups"] == "true"
    assert "pageToken" not in first
    assert second["pageToken"] == "p2"


async def test_group_member_makes_space_unverifiable(http: httpx.AsyncClient,
                                                     router: respx.MockRouter) -> None:
    router.get(MEMBERS_URL).mock(return_value=httpx.Response(200, json={"memberships": [
        member("1", "alex.rivera@orcarehab.com"),
        {"name": f"{SPACE}/members/g", "state": "JOINED", "groupMember": {"name": "groups/x"}},
    ]}))
    with pytest.raises(MembershipUnverifiable):
        await chat_sender(http).list_member_emails(SPACE)


async def test_member_without_email_unverifiable_by_default(http: httpx.AsyncClient,
                                                            router: respx.MockRouter) -> None:
    router.get(MEMBERS_URL).mock(return_value=httpx.Response(
        200, json={"memberships": [member("123")]}))
    with pytest.raises(MembershipUnverifiable):
        await chat_sender(http).list_member_emails(SPACE)


async def test_member_email_resolved_via_directory(http: httpx.AsyncClient,
                                                   router: respx.MockRouter) -> None:
    router.get(MEMBERS_URL).mock(return_value=httpx.Response(
        200, json={"memberships": [member("123"), member("456")]}))
    d1 = router.get("https://admin.googleapis.com/admin/directory/v1/users/123").mock(
        return_value=httpx.Response(200, json={"primaryEmail": "Alex.Rivera@orcarehab.com"}))
    router.get("https://admin.googleapis.com/admin/directory/v1/users/456").mock(
        return_value=httpx.Response(403))
    resolver = DirectoryMemberEmailResolver(http, FakeToken("bot-user-token"))
    with pytest.raises(MembershipUnverifiable):  # 456 unresolvable -> fail closed
        await chat_sender(http, resolver=resolver).list_member_emails(SPACE)
    req = d1.calls.last.request
    assert req.url.params["viewType"] == "domain_public"
    assert req.headers["Authorization"] == "Bearer bot-user-token"
    assert await resolver.resolve("users/123") == "alex.rivera@orcarehab.com"


DIR_URL = "https://admin.googleapis.com/admin/directory/v1/users/{}"


async def test_directory_resolver_caches_only_definitive_results(
        http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    ok = router.get(DIR_URL.format("1")).mock(
        return_value=httpx.Response(200, json={"primaryEmail": "a@orcarehab.com"}))
    gone = router.get(DIR_URL.format("2")).mock(return_value=httpx.Response(404))
    flaky = router.get(DIR_URL.format("3")).mock(side_effect=[
        httpx.Response(503), httpx.Response(429),
        httpx.Response(403, json={"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
        httpx.ConnectError("down"),
        httpx.Response(200, json={"primaryEmail": "c@orcarehab.com"})])
    noscope = router.get(DIR_URL.format("4")).mock(return_value=httpx.Response(403))
    r = DirectoryMemberEmailResolver(http, FakeToken("bot-user-token"))
    for _ in range(2):
        assert await r.resolve("users/1") == "a@orcarehab.com"
        assert await r.resolve("users/2") is None
    assert ok.call_count == 1
    assert gone.call_count == 1
    with pytest.raises(DeliveryError) as e1:
        await r.resolve("users/3")
    assert e1.value.retryable
    with pytest.raises(RateLimited):
        await r.resolve("users/3")
    with pytest.raises(RateLimited):
        await r.resolve("users/3")
    with pytest.raises(DeliveryError):
        await r.resolve("users/3")
    assert await r.resolve("users/3") == "c@orcarehab.com"  # transient errors never cached
    assert flaky.call_count == 5
    assert await r.resolve("users/4") is None
    assert await r.resolve("users/4") is None
    assert noscope.call_count == 2  # non-definitive 403 not cached


async def test_transient_resolver_error_propagates_retryable(
        http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    router.get(MEMBERS_URL).mock(return_value=httpx.Response(
        200, json={"memberships": [member("9")]}))
    router.get(DIR_URL.format("9")).mock(return_value=httpx.Response(503))
    resolver = DirectoryMemberEmailResolver(http, FakeToken())
    with pytest.raises(DeliveryError) as ei:
        await chat_sender(http, resolver=resolver).list_member_emails(SPACE)
    assert ei.value.retryable
    assert not isinstance(ei.value, MembershipUnverifiable)


@pytest.mark.parametrize(("external_delivery", "delivery_enabled"),
                         [(False, True), (True, False)])
async def test_chat_adapter_refuses_when_delivery_not_allowed(
        http: httpx.AsyncClient, router: respx.MockRouter, external_delivery: bool,
        delivery_enabled: bool) -> None:
    route = router.post(MSG_URL).mock(return_value=httpx.Response(200, json={"name": "x"}))
    with pytest.raises(ModeViolation):
        await chat_sender(http, external_delivery=external_delivery,
                          delivery_enabled=delivery_enabled).post(
            ChatMessage(space=SPACE, text="t", request_id="r"))
    assert not route.called


async def test_invited_member_without_email_makes_space_unverifiable(
        http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    router.get(MEMBERS_URL).mock(return_value=httpx.Response(200, json={"memberships": [
        member("1", "alex.rivera@orcarehab.com"), member("7", state="INVITED")]}))
    with pytest.raises(MembershipUnverifiable):
        await chat_sender(http).list_member_emails(SPACE)
