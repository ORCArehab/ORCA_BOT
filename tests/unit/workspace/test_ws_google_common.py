from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.core.exceptions import (
    AuthorizationError,
    CredentialsExpired,
    GoogleAPIError,
    NotFoundError,
    RateLimited,
)
from app.integrations.google_auth.credentials import StaticCredentialsProvider
from app.integrations.google_common.client import GoogleApiClient, parse_retry_after
from app.integrations.google_common.errors import (
    GoogleBadRequest,
    GoogleConflict,
    GoogleGone,
    GoogleNotFound,
    GooglePermissionDenied,
    GooglePreconditionFailed,
)
from app.integrations.google_common.timeutil import format_rfc3339, parse_rfc3339

from .conftest import SleepRecorder

URL = "https://example.googleapis.com/v1/things"


def _err(status: int, reason: str | None = None, *, headers: dict[str, str] | None = None
         ) -> httpx.Response:
    body = {"error": {"code": status, "message": "SECRET-BODY-TEXT",
                      "errors": [{"reason": reason}] if reason else []}}
    return httpx.Response(status, json=body, headers=headers)


@respx.mock
async def test_bearer_header_and_json(api: GoogleApiClient) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={"ok": True}))
    assert await api.get_json(URL) == {"ok": True}
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok-1"


@respx.mock
async def test_429_retry_honors_retry_after(api: GoogleApiClient, sleeper: SleepRecorder
                                            ) -> None:
    respx.get(URL).mock(side_effect=[
        _err(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"n": 1})])
    assert await api.get_json(URL) == {"n": 1}
    assert sleeper.delays == [7.0]


@respx.mock
async def test_5xx_exponential_backoff_then_success(api: GoogleApiClient,
                                                    sleeper: SleepRecorder) -> None:
    respx.get(URL).mock(side_effect=[_err(503), _err(500), _err(502),
                                     httpx.Response(200, json={})])
    await api.get_json(URL)
    assert sleeper.delays == [0.5, 1.0, 2.0]  # rng=1.0 -> full cap


@respx.mock
async def test_429_exhausted_raises_rate_limited(http: httpx.AsyncClient) -> None:
    sleeper = SleepRecorder()
    api = GoogleApiClient(http, StaticCredentialsProvider(), max_retries=2, sleep=sleeper)
    respx.get(URL).mock(return_value=_err(429, headers={"Retry-After": "3"}))
    with pytest.raises(RateLimited) as exc:
        await api.get_json(URL)
    assert exc.value.retry_after_seconds == 3.0
    assert exc.value.retryable
    assert len(sleeper.delays) == 2


@respx.mock
async def test_5xx_exhausted_raises_google_api_error(http: httpx.AsyncClient) -> None:
    api = GoogleApiClient(http, StaticCredentialsProvider(), max_retries=1,
                          sleep=SleepRecorder())
    respx.get(URL).mock(return_value=_err(500))
    with pytest.raises(GoogleAPIError) as exc:
        await api.get_json(URL)
    assert exc.value.retryable


@respx.mock
async def test_403_rate_limit_reason_is_retried(api: GoogleApiClient) -> None:
    respx.get(URL).mock(side_effect=[_err(403, "userRateLimitExceeded"),
                                     httpx.Response(200, json={})])
    assert await api.get_json(URL) == {}


@respx.mock
async def test_403_permission_denied(api: GoogleApiClient) -> None:
    respx.get(URL).mock(return_value=_err(403, "forbidden"))
    with pytest.raises(GooglePermissionDenied) as exc:
        await api.get_json(URL)
    assert isinstance(exc.value, AuthorizationError)
    assert not exc.value.retryable
    assert "SECRET-BODY-TEXT" not in str(exc.value)


@respx.mock
async def test_401_refreshes_once_then_succeeds(api: GoogleApiClient,
                                                creds: StaticCredentialsProvider) -> None:
    respx.get(URL).mock(side_effect=[_err(401), httpx.Response(200, json={"a": 1})])
    assert await api.get_json(URL) == {"a": 1}
    assert creds.invalidations == 1


@respx.mock
async def test_401_twice_raises_credentials_expired(api: GoogleApiClient,
                                                    creds: StaticCredentialsProvider) -> None:
    respx.get(URL).mock(return_value=_err(401))
    with pytest.raises(CredentialsExpired):
        await api.get_json(URL)
    assert creds.invalidations == 1


@pytest.mark.parametrize(("status", "exc_type"), [
    (400, GoogleBadRequest), (404, GoogleNotFound), (409, GoogleConflict),
    (410, GoogleGone), (412, GooglePreconditionFailed)])
@respx.mock
async def test_error_translation(api: GoogleApiClient, status: int, exc_type: type) -> None:
    respx.get(URL).mock(return_value=_err(status))
    with pytest.raises(exc_type):
        await api.get_json(URL)


async def test_not_found_is_shared_not_found(api: GoogleApiClient) -> None:
    assert issubclass(GoogleNotFound, NotFoundError)


@respx.mock
async def test_transport_error_retried(api: GoogleApiClient) -> None:
    respx.get(URL).mock(side_effect=[httpx.ConnectTimeout("boom"),
                                     httpx.Response(200, json={})])
    assert await api.get_json(URL) == {}


@respx.mock
async def test_never_logs_bodies_or_tokens(api: GoogleApiClient,
                                           caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    respx.get(URL).mock(side_effect=[_err(503), _err(404)])
    with pytest.raises(GoogleNotFound):
        await api.get_json(URL, params={"syncToken": "SYNC-SECRET"})
    # NOTE: httpx's own INFO logger prints full URLs (incl. query tokens); A1's logging
    # config must raise the "httpx" logger to WARNING. Here we assert on OUR records only.
    ours = [r for r in caplog.records if r.name.startswith("app.")]
    text = " ".join(r.getMessage() + str(r.__dict__) for r in ours)
    assert "SECRET-BODY-TEXT" not in text
    assert "tok-1" not in text
    assert "SYNC-SECRET" not in text


def test_parse_retry_after_http_date() -> None:
    now = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
    assert parse_retry_after("Mon, 14 Dec 2026 17:00:10 GMT", now) == 10.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None


def test_rfc3339_roundtrip_with_nanoseconds() -> None:
    dt = parse_rfc3339("2026-12-14T17:00:00.123456789Z")
    assert dt == datetime(2026, 12, 14, 17, 0, 0, 123456, tzinfo=UTC)
    assert parse_rfc3339("2026-12-14T09:00:00-08:00") == datetime(2026, 12, 14, 17,
                                                                   tzinfo=UTC)
    assert format_rfc3339(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == \
        "2026-01-02T03:04:05.000Z"
    assert parse_rfc3339("nope") is None
