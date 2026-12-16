from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
import respx

from app.core.clock import FrozenClock
from app.core.exceptions import ConfigurationError, CredentialsExpired, GoogleAPIError
from app.integrations.google_auth.credentials import TOKEN_URI, BotCredentialsProvider

from .conftest import SleepRecorder

SECRET_NAME = "projects/orca-ai-local/secrets/orca-ai-bot-oauth/versions/latest"
SECRET = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret-xyz",
          "refresh_token": "rt-original", "bot_email": "orcabot@orcarehab.com"}


class FakeSecrets:
    def __init__(self, value: str) -> None:
        self.values = {SECRET_NAME: value}
        self.reads = 0
        self.writes: list[tuple[str, str]] = []

    async def get_secret(self, name: str) -> str:
        self.reads += 1
        return self.values[name]

    async def set_secret(self, name: str, value: str) -> None:
        self.writes.append((name, value))
        self.values[name] = value


def _provider(http: httpx.AsyncClient, clock: FrozenClock, secrets: FakeSecrets
              ) -> BotCredentialsProvider:
    return BotCredentialsProvider(secrets=secrets, secret_name=SECRET_NAME, http=http,
                                  clock=clock, sleep=SleepRecorder())


@respx.mock
async def test_refresh_and_cache(http: httpx.AsyncClient, clock: FrozenClock) -> None:
    secrets = FakeSecrets(json.dumps(SECRET))
    route = respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        200, json={"access_token": "at-1", "expires_in": 3599, "token_type": "Bearer"}))
    p = _provider(http, clock, secrets)
    assert await p.get_access_token() == "at-1"
    assert await p.get_access_token() == "at-1"
    assert route.call_count == 1
    form = dict(httpx.QueryParams(route.calls.last.request.content.decode()))
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == "rt-original"


@respx.mock
async def test_refreshes_before_expiry(http: httpx.AsyncClient, clock: FrozenClock) -> None:
    secrets = FakeSecrets(json.dumps(SECRET))
    route = respx.post(TOKEN_URI).mock(side_effect=[
        httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600}),
        httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})])
    p = _provider(http, clock, secrets)
    assert await p.get_access_token() == "at-1"
    clock.advance(seconds=3600 - 299)  # inside the 5-minute refresh margin
    assert await p.get_access_token() == "at-2"
    assert route.call_count == 2


@respx.mock
async def test_invalid_grant_maps_to_credentials_expired(http: httpx.AsyncClient,
                                                         clock: FrozenClock) -> None:
    respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        400, json={"error": "invalid_grant", "error_description": "Token has been revoked."}))
    with pytest.raises(CredentialsExpired) as exc:
        await _provider(http, clock, FakeSecrets(json.dumps(SECRET))).get_access_token()
    assert not exc.value.retryable


@respx.mock
async def test_invalid_client_is_configuration_error(http: httpx.AsyncClient,
                                                     clock: FrozenClock) -> None:
    respx.post(TOKEN_URI).mock(return_value=httpx.Response(401, json={"error": "invalid_client"}))
    with pytest.raises(ConfigurationError):
        await _provider(http, clock, FakeSecrets(json.dumps(SECRET))).get_access_token()


@respx.mock
async def test_5xx_retried_then_fails(http: httpx.AsyncClient, clock: FrozenClock) -> None:
    route = respx.post(TOKEN_URI).mock(return_value=httpx.Response(503))
    with pytest.raises(GoogleAPIError):
        await _provider(http, clock, FakeSecrets(json.dumps(SECRET))).get_access_token()
    assert route.call_count == 3


@respx.mock
async def test_refresh_token_rotation_persisted(http: httpx.AsyncClient,
                                                clock: FrozenClock) -> None:
    secrets = FakeSecrets(json.dumps(SECRET))
    respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        200, json={"access_token": "at-1", "expires_in": 3600, "refresh_token": "rt-new"}))
    assert await _provider(http, clock, secrets).get_access_token() == "at-1"
    assert len(secrets.writes) == 1
    stored = json.loads(secrets.writes[0][1])
    assert stored["refresh_token"] == "rt-new"
    assert stored["client_id"] == SECRET["client_id"]
    assert stored["bot_email"] == "orcabot@orcarehab.com"


@pytest.mark.parametrize("raw", ["not json", "[]", json.dumps({"client_id": "x"})])
async def test_malformed_secret(http: httpx.AsyncClient, clock: FrozenClock, raw: str) -> None:
    with pytest.raises(ConfigurationError):
        await _provider(http, clock, FakeSecrets(raw)).get_access_token()


@respx.mock
async def test_concurrent_callers_single_refresh(http: httpx.AsyncClient,
                                                 clock: FrozenClock) -> None:
    route = respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        200, json={"access_token": "at-1", "expires_in": 3600}))
    p = _provider(http, clock, FakeSecrets(json.dumps(SECRET)))
    tokens = await asyncio.gather(*(p.get_access_token() for _ in range(10)))
    assert set(tokens) == {"at-1"}
    assert route.call_count == 1


@respx.mock
async def test_invalidate_forces_refresh_and_secret_reread(http: httpx.AsyncClient,
                                                           clock: FrozenClock) -> None:
    secrets = FakeSecrets(json.dumps(SECRET))
    respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        200, json={"access_token": "at-1", "expires_in": 3600}))
    p = _provider(http, clock, secrets)
    await p.get_access_token()
    p.invalidate()
    await p.get_access_token()
    assert secrets.reads == 2


@respx.mock
async def test_no_secret_material_logged(http: httpx.AsyncClient, clock: FrozenClock,
                                         caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app")
    respx.post(TOKEN_URI).mock(return_value=httpx.Response(
        200, json={"access_token": "at-SECRET", "expires_in": 3600, "refresh_token": "rt-NEW"}))
    await _provider(http, clock, FakeSecrets(json.dumps(SECRET))).get_access_token()
    text = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records
                    if r.name.startswith("app."))
    for needle in ("at-SECRET", "rt-NEW", "rt-original", "csecret-xyz"):
        assert needle not in text
