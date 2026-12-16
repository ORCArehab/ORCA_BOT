"""Inbound request verification (``app.domain.ports.RequestVerifier``).

Verifiers
---------
* :class:`GoogleRequestVerifier` — production verifier.

  - **Google OIDC** bearer tokens sent by Pub/Sub push, Cloud Tasks and Cloud Scheduler:
    RS256 signature against Google's published certificates (fetched with the injected
    ``httpx.AsyncClient`` and cached per ``Cache-Control: max-age``), ``iss`` in
    {``https://accounts.google.com``, ``accounts.google.com``}, ``aud`` ==
    ``settings.push_auth_audience``, ``exp``/``iat`` with a small leeway (injected clock),
    ``email_verified`` true and ``email`` in the caller-supplied service-account allowlist.
    An empty allowlist is rejected outside ``local``/``test`` (fail closed).
  - **Calendar channel token**: constant-time comparison with the secret held in the
    ``SecretProvider`` (``settings.calendar_channel_token_secret_name``). The secret may hold
    several newline/comma-separated tokens to allow zero-downtime rotation (current+previous).
  - **Google Chat app** bearer tokens. Two documented configurations (Google Chat
    "Verify requests from Google Chat"):

      * *Authentication audience = project number* (``settings.chat_app_project_number`` set):
        a JWT self-signed by ``chat@system.gserviceaccount.com``; ``iss`` must equal that
        address, ``aud`` the project number; keys from
        ``https://www.googleapis.com/service_accounts/v1/metadata/x509/chat@system.gserviceaccount.com``.
      * *Authentication audience = HTTP endpoint URL* (project number unset): a Google-signed
        OIDC ID token whose ``email`` is ``chat@system.gserviceaccount.com`` (verified) and
        ``aud`` is the endpoint URL (``{public_base_url}/chat/events``).

  - **Human principals** (used by :mod:`app.security.auth`): Google ID tokens (``hd`` must
    equal the org domain) and IAP assertions (ES256, ``iss`` ``https://cloud.google.com/iap``).

* :class:`StaticTestVerifier` — accepts a fixed, well-known fake token. Its constructor
  refuses any environment other than ``local``/``test``, so it cannot be selected in staging
  or production even by mis-wiring.

Replay protection
-----------------
* Calendar push: monotonic ``X-Goog-Message-Number`` per channel
  (``SubscriptionRepository.record_message_number``) — enforced by the webhook (Agent 2).
* Pub/Sub / Workspace Events: :func:`check_event_freshness` bounds ``publishTime`` /
  ``ce-time`` to a window (default 7 days old / 5 minutes in the future, matching Pub/Sub's
  default retention so that legitimate redeliveries are not dropped). Duplicate deliveries
  are neutralised by job idempotency keys (``meet-event:{ce_id}``,
  ``calendar-sync:push:{channel_id}:{message_number}``): replaying a captured, still-valid
  push only re-enqueues an existing job, which is a no-op.
* OIDC tokens are short-lived (≤ 1 h) and audience-bound, so a token captured for another
  service cannot be replayed here.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

import httpx
from google.auth import crypt
from google.auth.crypt import es256

from app.core.config import Settings
from app.core.exceptions import ConfigurationError, WebhookVerificationError
from app.domain.enums import Environment
from app.domain.ports import Clock, SecretProvider

logger = logging.getLogger(__name__)

GOOGLE_OIDC_CERTS_URL: Final = "https://www.googleapis.com/oauth2/v1/certs"
CHAT_ISSUER: Final = "chat@system.gserviceaccount.com"
CHAT_CERTS_URL: Final = (
    "https://www.googleapis.com/service_accounts/v1/metadata/x509/chat@system.gserviceaccount.com"
)
IAP_CERTS_URL: Final = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_ISSUER: Final = "https://cloud.google.com/iap"
GOOGLE_ISSUERS: Final[frozenset[str]] = frozenset(
    {"https://accounts.google.com", "accounts.google.com"}
)
LOCAL_ENVIRONMENTS: Final[frozenset[Environment]] = frozenset(
    {Environment.LOCAL, Environment.TEST}
)

DEFAULT_LEEWAY: Final = timedelta(seconds=30)
MAX_TOKEN_LIFETIME: Final = timedelta(hours=1, minutes=5)
_MAX_TOKEN_LENGTH: Final = 8192

# Well-known fake values accepted ONLY by StaticTestVerifier (local/test).
STATIC_TEST_OIDC_TOKEN: Final = "orca-test-oidc-token"  # noqa: S105 - test-only constant
STATIC_TEST_CHAT_TOKEN: Final = "orca-test-chat-token"  # noqa: S105 - test-only constant


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def extract_bearer(authorization_header: str | None) -> str:
    """Return the bearer token or raise WebhookVerificationError."""
    if not authorization_header:
        raise WebhookVerificationError("Missing Authorization header")
    scheme, _, token = authorization_header.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        raise WebhookVerificationError("Authorization header is not a bearer token")
    if len(token) > _MAX_TOKEN_LENGTH:
        raise WebhookVerificationError("Bearer token too long")
    return token


def _parse_numeric_date(claims: Mapping[str, Any], name: str) -> datetime | None:
    value = claims.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise WebhookVerificationError(f"Token claim {name} is not numeric")
    return datetime.fromtimestamp(float(value), tz=UTC)


class _Verifier(Protocol):
    def verify(self, message: bytes, signature: bytes) -> bool: ...


@dataclass(frozen=True, slots=True)
class JwtExpectations:
    issuers: frozenset[str]
    audiences: frozenset[str]
    algorithms: frozenset[str]
    leeway: timedelta = DEFAULT_LEEWAY
    max_lifetime: timedelta | None = MAX_TOKEN_LIFETIME


class CertificateCache:
    """Fetches and caches public signing keys from a Google endpoint.

    Supports the x509 PEM map format (``{"kid": "-----BEGIN CERTIFICATE-----..."}``) and JWK
    sets (``{"keys": [...]}``). Unknown ``kid`` triggers at most one refresh per
    ``min_refresh_interval`` to absorb key rotation without enabling fetch amplification.
    """

    def __init__(
        self,
        url: str,
        http: httpx.AsyncClient,
        clock: Clock,
        *,
        default_ttl: timedelta = timedelta(hours=1),
        max_ttl: timedelta = timedelta(hours=24),
        min_refresh_interval: timedelta = timedelta(seconds=30),
        timeout_seconds: float = 10.0,
    ) -> None:
        self._url = url
        self._http = http
        self._clock = clock
        self._default_ttl = default_ttl
        self._max_ttl = max_ttl
        self._min_refresh = min_refresh_interval
        self._timeout = timeout_seconds
        self._keys: dict[str, _Verifier] = {}
        self._expires_at: datetime | None = None
        self._last_fetch: datetime | None = None
        self._lock = asyncio.Lock()

    async def get(self, kid: str) -> _Verifier | None:
        now = self._clock.now()
        if self._expires_at is None or now >= self._expires_at:
            await self._refresh(force=True)
        verifier = self._keys.get(kid)
        if verifier is None:
            await self._refresh(force=False)
            verifier = self._keys.get(kid)
        return verifier

    async def _refresh(self, *, force: bool) -> None:
        async with self._lock:
            now = self._clock.now()
            if not force and self._last_fetch and now - self._last_fetch < self._min_refresh:
                return
            if force and self._expires_at is not None and now < self._expires_at:
                return  # another coroutine refreshed while we waited
            try:
                response = await self._http.get(self._url, timeout=self._timeout)
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                logger.warning(
                    "certificate fetch failed",
                    extra={"url": self._url, "error_type": type(exc).__name__},
                )
                if not self._keys:
                    raise WebhookVerificationError("Unable to fetch signing keys") from None
                # Keep serving the previous keys; back off before the next attempt.
                self._last_fetch = now
                self._expires_at = now + self._min_refresh
                return
            self._keys = _parse_keys(data)
            self._last_fetch = now
            self._expires_at = now + self._ttl_from(response.headers.get("cache-control"))

    def _ttl_from(self, cache_control: str | None) -> timedelta:
        if cache_control:
            match = re.search(r"max-age=(\d+)", cache_control)
            if match:
                return min(timedelta(seconds=int(match.group(1))), self._max_ttl)
        return self._default_ttl


def _parse_keys(data: Any) -> dict[str, _Verifier]:
    keys: dict[str, _Verifier] = {}
    if isinstance(data, Mapping) and isinstance(data.get("keys"), list):
        for jwk in data["keys"]:
            if not isinstance(jwk, Mapping) or not isinstance(jwk.get("kid"), str):
                continue
            verifier = _verifier_from_jwk(jwk)
            if verifier is not None:
                keys[jwk["kid"]] = verifier
        return keys
    if isinstance(data, Mapping):
        for kid, pem in data.items():
            if isinstance(kid, str) and isinstance(pem, str):
                try:
                    keys[kid] = crypt.RSAVerifier.from_string(pem)  # type: ignore[no-untyped-call]
                except Exception:
                    try:
                        keys[kid] = es256.ES256Verifier.from_string(pem)
                    except Exception:
                        logger.warning("ignoring unparseable signing certificate")
    return keys


def _verifier_from_jwk(jwk: Mapping[str, Any]) -> _Verifier | None:
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    def _int(field: str) -> int:
        return int.from_bytes(_b64url_decode(str(jwk[field])), "big")

    try:
        kty = jwk.get("kty")
        if kty == "RSA":
            rsa_key = rsa.RSAPublicNumbers(_int("e"), _int("n")).public_key()
            return crypt.RSAVerifier(rsa_key)  # type: ignore[no-untyped-call]
        if kty == "EC" and jwk.get("crv") == "P-256":
            ec_key = ec.EllipticCurvePublicNumbers(
                _int("x"), _int("y"), ec.SECP256R1()
            ).public_key()
            return es256.ES256Verifier(ec_key)
    except Exception:
        logger.warning("ignoring unparseable JWK")
    return None


async def verify_jwt(
    token: str,
    *,
    keys: CertificateCache,
    expectations: JwtExpectations,
    now: datetime,
) -> dict[str, Any]:
    """Verify a compact JWS and its registered claims. Returns the claims dict.

    Rejects: malformed tokens, ``alg`` outside the allowlist (incl. ``none``/HS*), unknown
    ``kid``, bad signatures, wrong ``iss``/``aud``, expired/not-yet-valid tokens, tokens
    issued in the future, and tokens whose lifetime exceeds ``max_lifetime``.
    """
    parts = token.split(".")
    if len(parts) != 3 or not all(parts[:2]) or not parts[2]:
        raise WebhookVerificationError("Malformed token")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except Exception:
        raise WebhookVerificationError("Malformed token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise WebhookVerificationError("Malformed token")

    alg = header.get("alg")
    if alg not in expectations.algorithms:
        raise WebhookVerificationError("Token algorithm not allowed")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise WebhookVerificationError("Token has no key id")
    verifier = await keys.get(kid)
    if verifier is None:
        raise WebhookVerificationError("Token signed with unknown key")
    signed = f"{parts[0]}.{parts[1]}".encode("ascii")
    try:
        valid = verifier.verify(signed, signature)
    except Exception:
        valid = False
    if not valid:
        raise WebhookVerificationError("Invalid token signature")

    iss = claims.get("iss")
    if iss not in expectations.issuers:
        raise WebhookVerificationError("Unexpected token issuer")
    aud = claims.get("aud")
    token_auds = {aud} if isinstance(aud, str) else set(aud) if isinstance(aud, list) else set()
    if not token_auds & expectations.audiences:
        raise WebhookVerificationError("Unexpected token audience")

    leeway = expectations.leeway
    exp = _parse_numeric_date(claims, "exp")
    iat = _parse_numeric_date(claims, "iat")
    nbf = _parse_numeric_date(claims, "nbf")
    if exp is None or iat is None:
        raise WebhookVerificationError("Token missing exp/iat")
    if now > exp + leeway:
        raise WebhookVerificationError("Token expired")
    if iat > now + leeway:
        raise WebhookVerificationError("Token issued in the future")
    if nbf is not None and nbf > now + leeway:
        raise WebhookVerificationError("Token not yet valid")
    if expectations.max_lifetime is not None and exp - iat > expectations.max_lifetime:
        raise WebhookVerificationError("Token lifetime too long")
    return claims


def _normalize_emails(values: Iterable[str]) -> frozenset[str]:
    return frozenset(v.strip().lower() for v in values if v and v.strip())


def check_event_freshness(
    event_time: datetime | None,
    now: datetime,
    *,
    max_age: timedelta = timedelta(days=7),
    max_future_skew: timedelta = timedelta(minutes=5),
    required: bool = False,
) -> None:
    """Bound a push message's ``publishTime`` / ``ce-time`` to a sane window.

    Raises WebhookVerificationError if the timestamp is older than ``max_age`` or further
    in the future than ``max_future_skew``. ``required=True`` also rejects a missing time.
    Duplicates *inside* the window are handled by job idempotency keys, not here.
    """
    if event_time is None:
        if required:
            raise WebhookVerificationError("Event timestamp missing")
        return
    if event_time.tzinfo is None:
        raise WebhookVerificationError("Event timestamp must be timezone-aware")
    if event_time < now - max_age:
        raise WebhookVerificationError("Event too old (possible replay)")
    if event_time > now + max_future_skew:
        raise WebhookVerificationError("Event timestamp in the future")


def parse_rfc3339(value: str | None) -> datetime | None:
    """Parse ``publishTime`` / ``ce-time`` values; returns None when absent or invalid."""
    if not value:
        return None
    try:
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        # Python <3.11-compatible trimming of nanoseconds (Pub/Sub sends up to 9 digits).
        text = re.sub(r"(\.\d{6})\d+", r"\1", text)
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# ---------------------------------------------------------------------------------------------
# Production verifier
# ---------------------------------------------------------------------------------------------


class GoogleRequestVerifier:
    """Production ``RequestVerifier`` (plus human-principal token verification)."""

    def __init__(
        self,
        settings: Settings,
        *,
        secrets: SecretProvider,
        clock: Clock,
        http: httpx.AsyncClient,
        leeway: timedelta = DEFAULT_LEEWAY,
        oidc_keys: CertificateCache | None = None,
        chat_keys: CertificateCache | None = None,
        iap_keys: CertificateCache | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = secrets
        self._clock = clock
        self._leeway = leeway
        self._oidc_keys = oidc_keys or CertificateCache(GOOGLE_OIDC_CERTS_URL, http, clock)
        self._chat_keys = chat_keys or CertificateCache(CHAT_CERTS_URL, http, clock)
        self._iap_keys = iap_keys or CertificateCache(IAP_CERTS_URL, http, clock)
        self._is_local = settings.environment in LOCAL_ENVIRONMENTS

    # -- machine callers ----------------------------------------------------------------------

    async def verify_google_oidc(
        self, authorization_header: str | None, *, allowed_service_accounts: Sequence[str]
    ) -> str:
        allowed = _normalize_emails(allowed_service_accounts)
        if not allowed and not self._is_local:
            # Fail closed: an unconfigured allowlist must never mean "anyone with a token".
            raise WebhookVerificationError("No service accounts are allowlisted for this route")
        audience = (self._settings.push_auth_audience or "").strip()
        if not audience:
            raise WebhookVerificationError("OIDC audience is not configured")
        token = extract_bearer(authorization_header)
        claims = await verify_jwt(
            token,
            keys=self._oidc_keys,
            expectations=JwtExpectations(
                issuers=GOOGLE_ISSUERS,
                audiences=frozenset({audience}),
                algorithms=frozenset({"RS256"}),
                leeway=self._leeway,
            ),
            now=self._clock.now(),
        )
        email = _verified_email(claims)
        if allowed and email not in allowed:
            raise WebhookVerificationError("Caller service account not allowlisted")
        return email

    async def verify_calendar_channel_token(self, token: str | None) -> None:
        if not token:
            raise WebhookVerificationError("Missing channel token")
        secret = await self._secrets.get_secret(self._settings.calendar_channel_token_secret_name)
        if not constant_time_match(token, _split_tokens(secret)):
            raise WebhookVerificationError("Invalid channel token")

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        """Verify a Google Chat interaction per ``settings.chat_app_auth_mode``:

        * ``project_number``: JWT self-signed by ``chat@system.gserviceaccount.com``
          (``iss``), ``aud`` = ``chat_app_project_number``, keys from the Chat x509 endpoint.
        * ``endpoint_url``: Google-signed OIDC ID token, ``aud`` = ``chat_app_audience``
          (default ``{public_base_url}/chat/events``), ``email`` = chat@system… (verified).
        * ``addon``: Google-signed OIDC ID token for the Workspace add-on service account,
          ``aud`` = ``chat_app_audience``, ``email`` = ``chat_addon_service_account``.

        Unknown modes or missing required values fail closed.
        """
        token = extract_bearer(authorization_header)
        mode = chat_auth_mode(self._settings)
        now = self._clock.now()
        if mode == CHAT_MODE_PROJECT_NUMBER:
            project_number = (self._settings.chat_app_project_number or "").strip()
            if not project_number:
                raise WebhookVerificationError("Chat project number is not configured")
            await verify_jwt(
                token,
                keys=self._chat_keys,
                expectations=JwtExpectations(
                    issuers=frozenset({CHAT_ISSUER}),
                    audiences=frozenset({project_number}),
                    algorithms=frozenset({"RS256"}),
                    leeway=self._leeway,
                ),
                now=now,
            )
            return
        if mode == CHAT_MODE_ENDPOINT_URL:
            expected_email = CHAT_ISSUER
        elif mode == CHAT_MODE_ADDON:
            expected_email = (self._settings.chat_addon_service_account or "").strip().lower()
            if not expected_email:
                raise WebhookVerificationError("Chat add-on service account is not configured")
        else:
            raise WebhookVerificationError("Unknown Chat authentication mode")
        claims = await verify_jwt(
            token,
            keys=self._oidc_keys,
            expectations=JwtExpectations(
                issuers=GOOGLE_ISSUERS,
                audiences=frozenset({chat_endpoint_audience(self._settings)}),
                algorithms=frozenset({"RS256"}),
                leeway=self._leeway,
            ),
            now=now,
        )
        if _verified_email(claims) != expected_email:
            raise WebhookVerificationError("Chat token not issued for the expected identity")

    # -- human principals ---------------------------------------------------------------------

    async def verify_user_id_token(self, token: str, *, audiences: Sequence[str]
                                   ) -> dict[str, Any]:
        """Google-signed ID token for a Workspace user. ``hd`` must equal the org domain."""
        auds = frozenset(a for a in audiences if a)
        if not auds:
            raise WebhookVerificationError("ID-token audience is not configured")
        claims = await verify_jwt(
            token,
            keys=self._oidc_keys,
            expectations=JwtExpectations(
                issuers=GOOGLE_ISSUERS, audiences=auds, algorithms=frozenset({"RS256"}),
                leeway=self._leeway,
            ),
            now=self._clock.now(),
        )
        _verified_email(claims)
        self._require_hosted_domain(claims)
        return claims

    async def verify_iap_assertion(self, assertion: str, *, audience: str) -> dict[str, Any]:
        """Verify an ``x-goog-iap-jwt-assertion`` (ES256, issuer cloud.google.com/iap)."""
        if not audience:
            raise WebhookVerificationError("IAP audience is not configured")
        if len(assertion) > _MAX_TOKEN_LENGTH:
            raise WebhookVerificationError("IAP assertion too long")
        claims = await verify_jwt(
            assertion,
            keys=self._iap_keys,
            expectations=JwtExpectations(
                issuers=frozenset({IAP_ISSUER}), audiences=frozenset({audience}),
                algorithms=frozenset({"ES256"}), leeway=self._leeway, max_lifetime=None,
            ),
            now=self._clock.now(),
        )
        email = claims.get("email")
        if not isinstance(email, str) or not email:
            raise WebhookVerificationError("IAP assertion has no email")
        self._require_hosted_domain(claims)
        return claims

    def _require_hosted_domain(self, claims: Mapping[str, Any]) -> None:
        hd = claims.get("hd")
        if not isinstance(hd, str) or hd.lower() != self._settings.org_domain.lower():
            raise WebhookVerificationError("Token is not from the organization's domain")


def _verified_email(claims: Mapping[str, Any]) -> str:
    email = claims.get("email")
    verified = claims.get("email_verified")
    if verified is not True and verified != "true":
        raise WebhookVerificationError("Token email not verified")
    if not isinstance(email, str) or not email:
        raise WebhookVerificationError("Token has no email")
    return email.strip().lower()


CHAT_MODE_PROJECT_NUMBER: Final = "project_number"
CHAT_MODE_ENDPOINT_URL: Final = "endpoint_url"
CHAT_MODE_ADDON: Final = "addon"
CHAT_AUTH_MODES: Final = frozenset({CHAT_MODE_PROJECT_NUMBER, CHAT_MODE_ENDPOINT_URL,
                                    CHAT_MODE_ADDON})


def chat_auth_mode(settings: Settings) -> str:
    return (settings.chat_app_auth_mode or "").strip().lower()


def chat_endpoint_audience(settings: Settings) -> str:
    override = (settings.chat_app_audience or "").strip()
    if override:
        return override
    return settings.public_base_url.rstrip("/") + "/chat/events"


def _split_tokens(secret: str) -> list[str]:
    return [t.strip() for t in re.split(r"[\n,]", secret) if t.strip()]


def constant_time_match(candidate: str, expected: Sequence[str]) -> bool:
    """Compare ``candidate`` against every expected value without early exit."""
    if not expected:
        return False
    cand = candidate.encode("utf-8")
    result = False
    for value in expected:
        result |= hmac.compare_digest(cand, value.encode("utf-8"))
    return result


# ---------------------------------------------------------------------------------------------
# Local / test verifier
# ---------------------------------------------------------------------------------------------


class StaticTestVerifier:
    """Deterministic verifier for local development and tests.

    * OIDC: ``Bearer orca-test-oidc-token`` (caller = first allowlisted SA or
      ``test-invoker@local.test``) or ``Bearer orca-test-oidc-token:<sa-email>`` (the email
      must be allowlisted when the allowlist is non-empty).
    * Chat: ``Bearer orca-test-chat-token``.
    * Calendar channel token: compared (constant time) with the SecretProvider value, exactly
      like the production verifier.

    Constructing it outside ``local``/``test`` raises ConfigurationError.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        secrets: SecretProvider,
        oidc_token: str = STATIC_TEST_OIDC_TOKEN,
        chat_token: str = STATIC_TEST_CHAT_TOKEN,
        on_verify: Callable[[str], None] | None = None,
    ) -> None:
        if settings.environment not in LOCAL_ENVIRONMENTS:
            raise ConfigurationError(
                "StaticTestVerifier is only permitted when ORCA_ENVIRONMENT is local or test"
            )
        self._settings = settings
        self._secrets = secrets
        self._oidc_token = oidc_token
        self._chat_token = chat_token
        self._on_verify = on_verify

    async def verify_google_oidc(
        self, authorization_header: str | None, *, allowed_service_accounts: Sequence[str]
    ) -> str:
        token = extract_bearer(authorization_header)
        allowed = _normalize_emails(allowed_service_accounts)
        base, sep, email = token.partition(":")
        if not hmac.compare_digest(base.encode(), self._oidc_token.encode()):
            raise WebhookVerificationError("Invalid test OIDC token")
        caller = email.strip().lower() if sep else (
            sorted(allowed)[0] if allowed else "test-invoker@local.test"
        )
        if allowed and caller not in allowed:
            raise WebhookVerificationError("Caller service account not allowlisted")
        if self._on_verify:
            self._on_verify(caller)
        return caller

    async def verify_calendar_channel_token(self, token: str | None) -> None:
        if not token:
            raise WebhookVerificationError("Missing channel token")
        secret = await self._secrets.get_secret(self._settings.calendar_channel_token_secret_name)
        if not constant_time_match(token, _split_tokens(secret)):
            raise WebhookVerificationError("Invalid channel token")

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        token = extract_bearer(authorization_header)
        if not hmac.compare_digest(token.encode(), self._chat_token.encode()):
            raise WebhookVerificationError("Invalid test Chat token")
