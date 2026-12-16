"""Request verification: Google OIDC, Chat bearer, IAP, channel token, replay helpers,
StaticTestVerifier confinement. Keys are generated locally; Google cert endpoints are mocked
with respx (no network)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sec_helpers import NOW, EcKey, RsaKey, b64url, make_settings, oidc_claims

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import ConfigurationError, WebhookVerificationError
from app.domain.enums import Environment, OperatingMode
from app.security.secrets import LocalSecretProvider
from app.security.verification import (
    CHAT_CERTS_URL,
    CHAT_ISSUER,
    GOOGLE_OIDC_CERTS_URL,
    IAP_CERTS_URL,
    STATIC_TEST_CHAT_TOKEN,
    STATIC_TEST_OIDC_TOKEN,
    GoogleRequestVerifier,
    StaticTestVerifier,
    check_event_freshness,
    constant_time_match,
    parse_rfc3339,
)

AUD = "https://orca-ai.example.run.app"
PUSH_SA = "pubsub-push@orca-ai-test.iam.gserviceaccount.com"
TASKS_SA = "tasks-invoker@orca-ai-test.iam.gserviceaccount.com"
CHANNEL_SECRET = "projects/orca-test/secrets/orca-ai-calendar-channel-token/versions/latest"


def staging_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": Environment.STAGING, "mode": OperatingMode.PREVIEW,
        "push_auth_audience": AUD, "public_base_url": AUD,
        "calendar_channel_token_secret_name": CHANNEL_SECRET,
    }
    base.update(kw)
    return make_settings(**base)


class DictSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.calls = 0

    async def get_secret(self, name: str) -> str:
        self.calls += 1
        return self.values[name]

    async def set_secret(self, name: str, value: str) -> None:
        self.values[name] = value


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def mock_google(google_key: RsaKey, chat_key: RsaKey, iap_key: EcKey
                ) -> respx.MockRouter:
    with respx.mock(assert_all_called=False) as router:
        router.get(GOOGLE_OIDC_CERTS_URL).mock(return_value=httpx.Response(
            200, json={google_key.kid: google_key.cert_pem},
            headers={"cache-control": "public, max-age=3600"}))
        router.get(CHAT_CERTS_URL).mock(return_value=httpx.Response(
            200, json={chat_key.kid: chat_key.cert_pem}))
        router.get(IAP_CERTS_URL).mock(return_value=httpx.Response(
            200, json={"keys": [iap_key.jwk]}))
        yield router


def make_verifier(http: httpx.AsyncClient, settings: Settings | None = None,
                  clock: FrozenClock | None = None) -> GoogleRequestVerifier:
    return GoogleRequestVerifier(
        settings or staging_settings(),
        secrets=DictSecrets({CHANNEL_SECRET: "chan-token-current\nchan-token-previous"}),
        clock=clock or FrozenClock(NOW),
        http=http,
    )


# ---------------------------------------------------------------------------------------------
# Google OIDC (Pub/Sub, Cloud Tasks, Scheduler)
# ---------------------------------------------------------------------------------------------


async def test_valid_oidc_token(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                google_key: RsaKey) -> None:
    token = google_key.sign(oidc_claims(aud=AUD))
    email = await make_verifier(http).verify_google_oidc(
        f"Bearer {token}", allowed_service_accounts=[PUSH_SA.upper()])
    assert email == PUSH_SA


async def test_certs_are_cached(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                google_key: RsaKey) -> None:
    verifier = make_verifier(http)
    token = google_key.sign(oidc_claims(aud=AUD))
    for _ in range(3):
        await verifier.verify_google_oidc(f"Bearer {token}", allowed_service_accounts=[PUSH_SA])
    assert mock_google.routes[0].call_count == 1


@pytest.mark.parametrize(
    ("claims", "message"),
    [
        (oidc_claims(aud=AUD, iat=int(NOW.timestamp()) - 7200,
                     exp=int(NOW.timestamp()) - 3600), "expired"),
        (oidc_claims(aud="https://other-service.run.app"), "audience"),
        (oidc_claims(aud=AUD, iss="https://evil.example.com"), "issuer"),
        (oidc_claims(aud=AUD, email="attacker@evil-project.iam.gserviceaccount.com"),
         "not allowlisted"),
        (oidc_claims(aud=AUD, email_verified=False), "not verified"),
        (oidc_claims(aud=AUD, email_verified=None), "not verified"),
        (oidc_claims(aud=AUD, iat=int(NOW.timestamp()) + 600,
                     exp=int(NOW.timestamp()) + 4200), "future"),
        (oidc_claims(aud=AUD, iat=int(NOW.timestamp()) - 60,
                     exp=int(NOW.timestamp()) + 86400), "lifetime"),
        (oidc_claims(aud=AUD, exp=None), "exp/iat"),
    ],
)
async def test_oidc_rejections(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                               google_key: RsaKey, claims: dict[str, Any], message: str
                               ) -> None:
    token = google_key.sign(claims)
    with pytest.raises(WebhookVerificationError, match=message):
        await make_verifier(http).verify_google_oidc(
            f"Bearer {token}", allowed_service_accounts=[PUSH_SA, TASKS_SA])


async def test_leeway_accepts_slightly_expired(mock_google: respx.MockRouter,
                                               http: httpx.AsyncClient, google_key: RsaKey
                                               ) -> None:
    claims = oidc_claims(aud=AUD, iat=int(NOW.timestamp()) - 3610,
                         exp=int(NOW.timestamp()) - 10)
    email = await make_verifier(http).verify_google_oidc(
        f"Bearer {google_key.sign(claims)}", allowed_service_accounts=[PUSH_SA])
    assert email == PUSH_SA


async def test_wrong_signing_key_rejected(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                          rogue_key: RsaKey) -> None:
    token = rogue_key.sign(oidc_claims(aud=AUD))  # same kid, attacker key
    with pytest.raises(WebhookVerificationError, match="signature"):
        await make_verifier(http).verify_google_oidc(f"Bearer {token}",
                                                     allowed_service_accounts=[PUSH_SA])


async def test_unknown_kid_rejected(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                    google_key: RsaKey) -> None:
    token = google_key.sign(oidc_claims(aud=AUD), kid="unknown-kid")
    with pytest.raises(WebhookVerificationError, match="unknown key"):
        await make_verifier(http).verify_google_oidc(f"Bearer {token}",
                                                     allowed_service_accounts=[PUSH_SA])


async def test_unsigned_alg_none_rejected(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                          google_key: RsaKey) -> None:
    header = b64url(json.dumps({"alg": "none", "kid": google_key.kid}).encode())
    payload = b64url(json.dumps(oidc_claims(aud=AUD)).encode())
    for token in (f"{header}.{payload}.", f"{header}.{payload}.AAAA"):
        with pytest.raises(WebhookVerificationError):
            await make_verifier(http).verify_google_oidc(f"Bearer {token}",
                                                         allowed_service_accounts=[PUSH_SA])


async def test_hs256_confusion_rejected(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                        google_key: RsaKey) -> None:
    import hashlib
    import hmac

    header = b64url(json.dumps({"alg": "HS256", "kid": google_key.kid}).encode())
    payload = b64url(json.dumps(oidc_claims(aud=AUD)).encode())
    sig = hmac.new(google_key.cert_pem.encode(), f"{header}.{payload}".encode(),
                   hashlib.sha256).digest()
    with pytest.raises(WebhookVerificationError, match="algorithm"):
        await make_verifier(http).verify_google_oidc(f"Bearer {header}.{payload}.{b64url(sig)}",
                                                     allowed_service_accounts=[PUSH_SA])


async def test_tampered_payload_rejected(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                         google_key: RsaKey) -> None:
    token = google_key.sign(oidc_claims(aud=AUD))
    h, _, s = token.split(".")
    evil = b64url(json.dumps(oidc_claims(aud=AUD, email=TASKS_SA)).encode())
    with pytest.raises(WebhookVerificationError, match="signature"):
        await make_verifier(http).verify_google_oidc(f"Bearer {h}.{evil}.{s}",
                                                     allowed_service_accounts=[TASKS_SA])


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer a b",
                                    "Bearer not-a-jwt", "Bearer a.b", "Bearer " + "a" * 9000])
async def test_malformed_headers_rejected(mock_google: respx.MockRouter,
                                          http: httpx.AsyncClient, header: str | None) -> None:
    with pytest.raises(WebhookVerificationError):
        await make_verifier(http).verify_google_oidc(header, allowed_service_accounts=[PUSH_SA])


async def test_empty_allowlist_rejected_outside_local(mock_google: respx.MockRouter,
                                                      http: httpx.AsyncClient,
                                                      google_key: RsaKey) -> None:
    token = google_key.sign(oidc_claims(aud=AUD))
    with pytest.raises(WebhookVerificationError, match="allowlisted"):
        await make_verifier(http).verify_google_oidc(f"Bearer {token}",
                                                     allowed_service_accounts=["", "  "])


async def test_cert_endpoint_failure_fails_closed(http: httpx.AsyncClient, google_key: RsaKey
                                                  ) -> None:
    with respx.mock() as router:
        router.get(GOOGLE_OIDC_CERTS_URL).mock(return_value=httpx.Response(503))
        with pytest.raises(WebhookVerificationError):
            await make_verifier(http).verify_google_oidc(
                f"Bearer {google_key.sign(oidc_claims(aud=AUD))}",
                allowed_service_accounts=[PUSH_SA])


# ---------------------------------------------------------------------------------------------
# Chat app bearer
# ---------------------------------------------------------------------------------------------


def chat_claims(**kw: Any) -> dict[str, Any]:
    iat = int(NOW.timestamp()) - 30
    claims: dict[str, Any] = {"iss": CHAT_ISSUER, "aud": "123456789012", "iat": iat,
                              "exp": iat + 3600}
    claims.update(kw)
    return claims


async def test_chat_project_number_mode(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                        chat_key: RsaKey, google_key: RsaKey) -> None:
    verifier = make_verifier(http, staging_settings(chat_app_project_number="123456789012"))
    await verifier.verify_chat_request(f"Bearer {chat_key.sign(chat_claims())}")
    for bad in (chat_key.sign(chat_claims(aud="999")),
                chat_key.sign(chat_claims(iss="https://accounts.google.com")),
                google_key.sign(chat_claims(), kid=chat_key.kid)):
        with pytest.raises(WebhookVerificationError):
            await verifier.verify_chat_request(f"Bearer {bad}")


async def test_chat_endpoint_url_mode(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                      google_key: RsaKey) -> None:
    verifier = make_verifier(http, staging_settings(chat_app_auth_mode="endpoint_url"))
    good = oidc_claims(aud=f"{AUD}/chat/events", email=CHAT_ISSUER)
    await verifier.verify_chat_request(f"Bearer {google_key.sign(good)}")
    for bad in (oidc_claims(aud=f"{AUD}/chat/events", email=PUSH_SA),
                oidc_claims(aud=AUD, email=CHAT_ISSUER)):
        with pytest.raises(WebhookVerificationError):
            await verifier.verify_chat_request(f"Bearer {google_key.sign(bad)}")


ADDON_SA = "service-123456789012@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"
ADDON_AUD = "https://orca-ai.example.run.app/chat/events"


async def test_chat_addon_mode(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                               google_key: RsaKey, chat_key: RsaKey) -> None:
    verifier = make_verifier(http, staging_settings(
        chat_app_auth_mode="addon", chat_addon_service_account=ADDON_SA.upper(),
        chat_app_audience=ADDON_AUD, chat_app_project_number="123456789012"))
    await verifier.verify_chat_request(
        f"Bearer {google_key.sign(oidc_claims(aud=ADDON_AUD, email=ADDON_SA))}")
    bad_tokens = [
        google_key.sign(oidc_claims(aud=ADDON_AUD, email=CHAT_ISSUER)),  # wrong identity
        google_key.sign(oidc_claims(aud=AUD, email=ADDON_SA)),  # wrong audience
        google_key.sign(oidc_claims(aud=ADDON_AUD, email=ADDON_SA, email_verified=False)),
        chat_key.sign(chat_claims()),  # project-number style token not accepted here
    ]
    for bad in bad_tokens:
        with pytest.raises(WebhookVerificationError):
            await verifier.verify_chat_request(f"Bearer {bad}")


@pytest.mark.parametrize(
    "overrides",
    [
        {"chat_app_auth_mode": "addon"},  # no add-on SA configured
        {"chat_app_auth_mode": "project_number", "chat_app_project_number": ""},
        {"chat_app_auth_mode": "something-else"},
    ],
)
async def test_chat_misconfiguration_fails_closed(mock_google: respx.MockRouter,
                                                  http: httpx.AsyncClient, google_key: RsaKey,
                                                  overrides: dict[str, Any]) -> None:
    verifier = make_verifier(http, staging_settings(**overrides))
    token = google_key.sign(oidc_claims(aud=f"{AUD}/chat/events", email=CHAT_ISSUER))
    with pytest.raises(WebhookVerificationError):
        await verifier.verify_chat_request(f"Bearer {token}")


# ---------------------------------------------------------------------------------------------
# Human principals (ID token / IAP)
# ---------------------------------------------------------------------------------------------


async def test_user_id_token_requires_hd(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                                         google_key: RsaKey) -> None:
    verifier = make_verifier(http)
    ok = oidc_claims(aud=AUD, email="alex.rivera@orcarehab.com", hd="orcarehab.com")
    claims = await verifier.verify_user_id_token(google_key.sign(ok), audiences=[AUD])
    assert claims["email"] == "alex.rivera@orcarehab.com"
    for bad in (oidc_claims(aud=AUD, email="someone@gmail.com"),
                oidc_claims(aud=AUD, email="x@evil.com", hd="evil.com"),
                oidc_claims(aud=AUD, email=PUSH_SA)):
        with pytest.raises(WebhookVerificationError):
            await verifier.verify_user_id_token(google_key.sign(bad), audiences=[AUD])


async def test_iap_assertion(mock_google: respx.MockRouter, http: httpx.AsyncClient,
                             iap_key: EcKey) -> None:
    verifier = make_verifier(http)
    iat = int(NOW.timestamp()) - 10
    aud = "/projects/123/global/backendServices/456"
    claims = {"iss": "https://cloud.google.com/iap", "aud": aud, "iat": iat, "exp": iat + 600,
              "email": "alex.rivera@orcarehab.com", "hd": "orcarehab.com", "sub": "accounts:1"}
    out = await verifier.verify_iap_assertion(iap_key.sign(claims), audience=aud)
    assert out["email"] == "alex.rivera@orcarehab.com"
    with pytest.raises(WebhookVerificationError):
        await verifier.verify_iap_assertion(iap_key.sign({**claims, "aud": "/other"}),
                                            audience=aud)
    with pytest.raises(WebhookVerificationError):
        await verifier.verify_iap_assertion(iap_key.sign({**claims, "hd": "evil.com"}),
                                            audience=aud)


# ---------------------------------------------------------------------------------------------
# Calendar channel token
# ---------------------------------------------------------------------------------------------


async def test_channel_token(http: httpx.AsyncClient) -> None:
    verifier = make_verifier(http)
    await verifier.verify_calendar_channel_token("chan-token-current")
    await verifier.verify_calendar_channel_token("chan-token-previous")  # rotation window
    for bad in (None, "", "chan-token", "chan-token-current ", "CHAN-TOKEN-CURRENT"):
        with pytest.raises(WebhookVerificationError):
            await verifier.verify_calendar_channel_token(bad)


def test_constant_time_match() -> None:
    assert constant_time_match("a", ["b", "a"])
    assert not constant_time_match("a", [])
    assert not constant_time_match("", ["a"])


# ---------------------------------------------------------------------------------------------
# Replay window helpers
# ---------------------------------------------------------------------------------------------


def test_event_freshness() -> None:
    check_event_freshness(NOW - timedelta(hours=1), NOW)
    check_event_freshness(None, NOW)
    with pytest.raises(WebhookVerificationError):
        check_event_freshness(None, NOW, required=True)
    with pytest.raises(WebhookVerificationError):
        check_event_freshness(NOW - timedelta(days=8), NOW)
    with pytest.raises(WebhookVerificationError):
        check_event_freshness(NOW + timedelta(minutes=10), NOW)
    with pytest.raises(WebhookVerificationError):
        check_event_freshness(NOW.replace(tzinfo=None), NOW)


def test_parse_rfc3339() -> None:
    parsed = parse_rfc3339("2026-12-16T14:59:59.123456789Z")
    assert parsed is not None
    assert parsed.tzinfo is not None
    assert parse_rfc3339("garbage") is None
    assert parse_rfc3339(None) is None
    assert parse_rfc3339("2026-12-16T14:59:59") is None  # naive refused


# ---------------------------------------------------------------------------------------------
# StaticTestVerifier confinement
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("env", [Environment.STAGING, Environment.PRODUCTION])
def test_static_verifier_refused_outside_local(env: Environment) -> None:
    kwargs: dict[str, Any] = {"environment": env, "mode": OperatingMode.PREVIEW}
    if env == Environment.PRODUCTION:
        kwargs.update(mode=OperatingMode.PRODUCTION, production_enabled=True,
                      ai_provider="openai", ai_provider_allowlist="mock,openai")
    settings = make_settings(**kwargs)
    with pytest.raises(ConfigurationError):
        StaticTestVerifier(settings, secrets=DictSecrets({}))


async def test_static_verifier_behaviour() -> None:
    settings = make_settings(calendar_channel_token_secret_name=CHANNEL_SECRET)
    secrets = LocalSecretProvider(settings, initial={CHANNEL_SECRET: "local-chan"}, environ={})
    v = StaticTestVerifier(settings, secrets=secrets)
    assert await v.verify_google_oidc(f"Bearer {STATIC_TEST_OIDC_TOKEN}",
                                      allowed_service_accounts=[PUSH_SA]) == PUSH_SA
    assert await v.verify_google_oidc(f"Bearer {STATIC_TEST_OIDC_TOKEN}:{TASKS_SA}",
                                      allowed_service_accounts=[PUSH_SA, TASKS_SA]) == TASKS_SA
    with pytest.raises(WebhookVerificationError):
        await v.verify_google_oidc(f"Bearer {STATIC_TEST_OIDC_TOKEN}:evil@x.com",
                                   allowed_service_accounts=[PUSH_SA])
    with pytest.raises(WebhookVerificationError):
        await v.verify_google_oidc("Bearer wrong", allowed_service_accounts=[])
    await v.verify_chat_request(f"Bearer {STATIC_TEST_CHAT_TOKEN}")
    with pytest.raises(WebhookVerificationError):
        await v.verify_chat_request("Bearer nope")
    await v.verify_calendar_channel_token("local-chan")
    with pytest.raises(WebhookVerificationError):
        await v.verify_calendar_channel_token("other")
