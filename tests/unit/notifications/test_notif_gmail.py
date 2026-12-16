"""Gmail adapter against a respx-mocked Gmail API (no network, no real credentials)."""

from __future__ import annotations

import base64
import email
import email.policy
import json
from email.header import decode_header, make_header

import httpx
import pytest
import respx

from app.core.exceptions import (
    DeliveryError,
    ModeViolation,
    PermanentDeliveryError,
    RateLimited,
)
from app.domain.models import EmailMessage
from app.integrations.gmail.sender import GMAIL_SEND_URL, GmailSender

SUBJECT = "ORCA AI | Meeting Recap — Weekly Clinic Ops Sync — Dec 16, 2026"


class FakeCreds:
    def __init__(self) -> None:
        self.calls = 0

    async def get_access_token(self) -> str:
        self.calls += 1
        return "fake-access-token"


async def _no_sleep(_: float) -> None:
    return None


def msg(**kw: object) -> EmailMessage:
    base: dict[str, object] = {
        "to": ("alex.rivera@orcarehab.com",), "subject": SUBJECT,
        "html_body": "<p>Hello — recap</p>", "text_body": "Hello — recap",
        "idempotency_key": "abc123",
    }
    base.update(kw)
    return EmailMessage(**base)  # type: ignore[arg-type]


def sender(http: httpx.AsyncClient, **kw: object) -> GmailSender:
    opts: dict[str, object] = {"external_delivery": True, "delivery_enabled": True}
    opts.update(kw)
    return GmailSender(http, FakeCreds(), sender_email="orcabot@orcarehab.com",
                       sender_name="ORCA AI", internal_domains={"orcarehab.com"},
                       sleep=_no_sleep, **opts)  # type: ignore[arg-type]


def decode_raw(request: httpx.Request) -> email.message.EmailMessage:
    body = json.loads(request.content)
    assert set(body) == {"raw"}
    raw = base64.urlsafe_b64decode(body["raw"])
    return email.message_from_bytes(raw, policy=email.policy.default)  # type: ignore[return-value]


async def test_send_builds_multipart_alternative(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    route = router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(
        200, json={"id": "18c0ffee", "threadId": "18c0ffee", "labelIds": ["SENT"]}))
    result = await sender(http).send(msg())
    assert result.provider_message_id == "18c0ffee"
    req = route.calls.last.request
    assert req.headers["Authorization"] == "Bearer fake-access-token"
    m = decode_raw(req)
    assert m.get_content_type() == "multipart/alternative"
    parts = [p.get_content_type() for p in m.iter_parts()]
    assert parts == ["text/plain", "text/html"]
    assert all(p.get_content_charset() == "utf-8" for p in m.iter_parts())
    assert str(m["From"]) == "ORCA AI <orcabot@orcarehab.com>"
    assert str(m["To"]) == "alex.rivera@orcarehab.com"
    assert m["X-ORCA-Idempotency-Key"] == "abc123"
    assert m["Auto-Submitted"] == "auto-generated"
    assert m["Message-ID"].endswith("@orcarehab.com>")
    # Subject on the wire is RFC 2047 encoded (em-dash is non-ASCII) and decodes exactly.
    raw_bytes = base64.urlsafe_b64decode(json.loads(req.content)["raw"])
    raw_subject = next(line for line in raw_bytes.split(b"\r\n") if line.startswith(b"Subject:"))
    assert b"=?utf-8?" in raw_subject.lower()
    assert str(make_header(decode_header(m["Subject"]))) == SUBJECT
    assert "Hello — recap" in m.get_body(("plain",)).get_content()  # type: ignore[union-attr]


@pytest.mark.parametrize("bad", ["partner@example.com", "eve@orcarehab.com.evil.io",
                                 "eve@sub.orcarehab.com", "a@b@orcarehab.com",
                                 "x@orcarehab.com, y@example.com"])
async def test_external_recipients_never_sent(
    http: httpx.AsyncClient, router: respx.MockRouter, bad: str) -> None:
    route = router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(200, json={"id": "1"}))
    with pytest.raises(PermanentDeliveryError):
        await sender(http).send(msg(to=("alex.rivera@orcarehab.com", bad)))
    assert not route.called


async def test_external_reply_to_blocked(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    route = router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(200, json={"id": "1"}))
    with pytest.raises(PermanentDeliveryError):
        await sender(http).send(msg(reply_to="x@example.com"))
    assert not route.called


async def test_429_retried_then_succeeds(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    route = router.post(GMAIL_SEND_URL).mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "1"},
                       json={"error": {"status": "RESOURCE_EXHAUSTED"}}),
        httpx.Response(200, json={"id": "ok"}),
    ])
    result = await sender(http).send(msg())
    assert result.provider_message_id == "ok"
    assert route.call_count == 2


async def test_429_exhausted_raises_rate_limited(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(RateLimited) as ei:
        await sender(http, max_retries=1).send(msg())
    assert ei.value.retryable
    assert ei.value.retry_after_seconds == 7.0


async def test_5xx_not_retried_in_process_but_retryable(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    """A 5xx may follow acceptance; Gmail has no idempotency => no in-process resend."""
    route = router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(DeliveryError) as ei:
        await sender(http).send(msg())
    assert ei.value.retryable
    assert not isinstance(ei.value, PermanentDeliveryError)
    assert route.call_count == 1


@pytest.mark.parametrize("status", [400, 403, 404])
async def test_4xx_permanent(
    http: httpx.AsyncClient, router: respx.MockRouter, status: int) -> None:
    router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(
        status, json={"error": {"status": "INVALID_ARGUMENT",
                                "message": "secret body text should not leak"}}))
    with pytest.raises(PermanentDeliveryError) as ei:
        await sender(http).send(msg())
    assert "secret body text" not in str(ei.value)


async def test_connect_error_retried(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    route = router.post(GMAIL_SEND_URL).mock(side_effect=[
        httpx.ConnectError("down"), httpx.Response(200, json={"id": "ok"})])
    assert (await sender(http).send(msg())).provider_message_id == "ok"
    assert route.call_count == 2


async def test_timeout_not_resent(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    route = router.post(GMAIL_SEND_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(DeliveryError):
        await sender(http).send(msg())
    assert route.call_count == 1


async def test_401_invalidates_cached_token_and_is_retryable(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    class InvalidatingCreds(FakeCreds):
        invalidated = 0

        def invalidate(self) -> None:
            self.invalidated += 1

    creds = InvalidatingCreds()
    router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(401))
    s = GmailSender(http, creds, sender_email="orcabot@orcarehab.com", sender_name="ORCA AI",
                    internal_domains={"orcarehab.com"}, sleep=_no_sleep,
                    external_delivery=True, delivery_enabled=True)
    with pytest.raises(DeliveryError) as ei:
        await s.send(msg())
    assert ei.value.retryable
    assert creds.invalidated == 1


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded",
                                    "dailyLimitExceeded"])
async def test_403_rate_limit_reasons_are_retryable(
    http: httpx.AsyncClient, router: respx.MockRouter, reason: str) -> None:
    body = {"error": {"code": 403, "status": "PERMISSION_DENIED",
                      "errors": [{"reason": reason, "domain": "usageLimits"}]}}
    route = router.post(GMAIL_SEND_URL).mock(side_effect=[
        httpx.Response(403, json=body), httpx.Response(200, json={"id": "ok"})])
    assert (await sender(http).send(msg())).provider_message_id == "ok"
    assert route.call_count == 2
    router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(403, json=body))
    with pytest.raises(RateLimited) as ei:
        await sender(http, max_retries=0).send(msg())
    assert ei.value.retryable


async def test_403_other_reason_permanent(
    http: httpx.AsyncClient, router: respx.MockRouter) -> None:
    router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(403, json={
        "error": {"status": "PERMISSION_DENIED", "errors": [{"reason": "forbidden"}]}}))
    with pytest.raises(PermanentDeliveryError):
        await sender(http).send(msg())


@pytest.mark.parametrize(("external_delivery", "delivery_enabled"),
                         [(False, True), (True, False), (False, False)])
async def test_adapter_refuses_when_delivery_not_allowed(
    http: httpx.AsyncClient, router: respx.MockRouter, external_delivery: bool,
    delivery_enabled: bool) -> None:
    route = router.post(GMAIL_SEND_URL).mock(return_value=httpx.Response(200, json={"id": "1"}))
    with pytest.raises(ModeViolation):
        await sender(http, external_delivery=external_delivery,
                     delivery_enabled=delivery_enabled).send(msg())
    assert not route.called
