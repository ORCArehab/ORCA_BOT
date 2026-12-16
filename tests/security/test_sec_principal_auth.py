"""get_principal: debug header confinement, ID-token / IAP auth, directory mapping."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sec_helpers import NOW, EcKey, RsaKey, make_settings, oidc_claims

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import OrcaError
from app.domain.enums import Environment, OperatingMode, Role
from app.domain.models import Principal
from app.permissions.directory import MockDirectory
from app.security.auth import get_principal
from app.security.secrets import LocalSecretProvider
from app.security.verification import (
    GOOGLE_OIDC_CERTS_URL,
    IAP_CERTS_URL,
    GoogleRequestVerifier,
    StaticTestVerifier,
)

AUD = "https://orca-ai.example.run.app"


class _NoSecrets:
    async def get_secret(self, name: str) -> str:
        raise AssertionError("not used")

    async def set_secret(self, name: str, value: str) -> None:
        raise AssertionError("not used")


def build_app(settings: Settings, verifier: Any, directory: MockDirectory | None = None
              ) -> FastAPI:
    app = FastAPI()
    app.state.container = SimpleNamespace(
        settings=settings, directory=directory or MockDirectory(), request_verifier=verifier)

    @app.exception_handler(OrcaError)
    async def _handler(_: Request, exc: OrcaError) -> JSONResponse:
        return JSONResponse({"code": exc.code}, status_code=exc.http_status)

    @app.get("/me")
    async def me(principal: Principal = Depends(get_principal)) -> dict[str, Any]:
        return {"email": principal.email, "roles": sorted(principal.roles)}

    return app


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


async def call(app: FastAPI, headers: dict[str, str]) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/me", headers=headers)


async def test_debug_header_local_test() -> None:
    settings = make_settings()
    app = build_app(settings, StaticTestVerifier(settings, secrets=_NoSecrets()))
    r = await call(app, {"X-Orca-Debug-User": "Alex.Rivera@orcarehab.com"})
    assert r.status_code == 200
    assert r.json() == {"email": "alex.rivera@orcarehab.com", "roles": ["EMPLOYEE"]}
    r = await call(app, {"X-Orca-Debug-User": "alex.rivera@orcarehab.com;ADMIN,IT"})
    assert r.json()["roles"] == ["ADMIN", "IT"]
    assert (await call(app, {"X-Orca-Debug-User": "x@y.com;SUPERUSER"})).status_code == 401
    assert (await call(app, {"X-Orca-Debug-User": "not-an-email"})).status_code == 401
    # inactive directory user refused even via debug header
    assert (await call(app, {"X-Orca-Debug-User": "riley.former@orcarehab.com"})
            ).status_code == 401
    # no credentials at all
    assert (await call(app, {})).status_code == 401


@pytest.mark.parametrize("env", [Environment.STAGING, Environment.PRODUCTION])
async def test_debug_header_refused_outside_local(env: Environment, http: httpx.AsyncClient
                                                  ) -> None:
    kwargs: dict[str, Any] = {"environment": env, "mode": OperatingMode.PREVIEW}
    if env == Environment.PRODUCTION:
        kwargs.update(mode=OperatingMode.PRODUCTION, production_enabled=True,
                      ai_provider="openai", ai_provider_allowlist="mock,openai")
    settings = make_settings(**kwargs)
    verifier = GoogleRequestVerifier(settings, secrets=_NoSecrets(), clock=FrozenClock(NOW),
                                     http=http)
    app = build_app(settings, verifier)
    r = await call(app, {"X-Orca-Debug-User": "morgan.diaz@orcarehab.com;ADMIN"})
    assert r.status_code == 401


async def test_id_token_principal(http: httpx.AsyncClient, google_key: RsaKey) -> None:
    settings = make_settings(environment=Environment.STAGING, mode=OperatingMode.PREVIEW,
                             public_base_url=AUD)
    verifier = GoogleRequestVerifier(settings, secrets=_NoSecrets(), clock=FrozenClock(NOW),
                                     http=http)
    directory = MockDirectory()
    app = build_app(settings, verifier, directory)
    with respx.mock(assert_all_called=False) as router:
        router.get(GOOGLE_OIDC_CERTS_URL).mock(return_value=httpx.Response(
            200, json={google_key.kid: google_key.cert_pem}))
        router.route(host="test").pass_through()
        good = google_key.sign(oidc_claims(aud=AUD, email="morgan.diaz@orcarehab.com",
                                           hd="orcarehab.com"))
        r = await call(app, {"Authorization": f"Bearer {good}"})
        assert r.status_code == 200, r.text
        assert r.json()["roles"] == ["ADMIN", "EMPLOYEE"]  # roles from the Directory
        unknown = google_key.sign(oidc_claims(aud=AUD, email="new.hire@orcarehab.com",
                                              hd="orcarehab.com"))
        assert (await call(app, {"Authorization": f"Bearer {unknown}"})).json()["roles"] == [
            "EMPLOYEE"]
        personal = google_key.sign(oidc_claims(aud=AUD, email="someone@gmail.com"))
        assert (await call(app, {"Authorization": f"Bearer {personal}"})).status_code == 401
        directory.set_active("morgan.diaz@orcarehab.com", False)
        assert (await call(app, {"Authorization": f"Bearer {good}"})).status_code == 401


async def test_iap_principal(http: httpx.AsyncClient, iap_key: EcKey,
                             monkeypatch: pytest.MonkeyPatch) -> None:
    aud = "/projects/1/global/backendServices/2"
    monkeypatch.setenv("ORCA_IAP_AUDIENCE", aud)
    settings = make_settings(environment=Environment.STAGING, mode=OperatingMode.PREVIEW)
    verifier = GoogleRequestVerifier(settings, secrets=_NoSecrets(), clock=FrozenClock(NOW),
                                     http=http)
    app = build_app(settings, verifier)
    iat = int(NOW.timestamp())
    claims = {"iss": "https://cloud.google.com/iap", "aud": aud, "iat": iat, "exp": iat + 600,
              "email": "jordan.lee@orcarehab.com", "hd": "orcarehab.com"}
    with respx.mock(assert_all_called=False) as router:
        router.get(IAP_CERTS_URL).mock(return_value=httpx.Response(
            200, json={"keys": [iap_key.jwk]}))
        router.route(host="test").pass_through()
        r = await call(app, {"x-goog-iap-jwt-assertion": iap_key.sign(claims)})
        assert r.status_code == 200
        assert set(r.json()["roles"]) == {Role.EMPLOYEE, Role.PROVIDER}
        r = await call(app, {"x-goog-iap-jwt-assertion": "garbage"})
        assert r.status_code == 401


async def test_static_verifier_has_no_token_auth() -> None:
    settings = make_settings()
    secrets = LocalSecretProvider(settings, environ={})
    app = build_app(settings, StaticTestVerifier(settings, secrets=secrets))
    assert (await call(app, {"Authorization": "Bearer anything"})).status_code == 401
