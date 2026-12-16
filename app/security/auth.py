"""Human-principal authentication for the ORCA AI API.

``get_principal`` is a FastAPI dependency. Accepted credentials, in order:

1. ``X-Orca-Debug-User: email[;ROLE,ROLE]`` — **only** when ``environment in {local, test}``.
   In staging/production the header is refused outright (401), never ignored, so that a
   misconfigured proxy or client cannot silently rely on it.
2. ``x-goog-iap-jwt-assertion`` — IAP-signed JWT (ES256). Requires an IAP audience
   (``settings.iap_audience`` once added to Settings — see contract change requests; until
   then the env var ``ORCA_IAP_AUDIENCE`` is consulted).
3. ``Authorization: Bearer <Google ID token>`` — Google-signed ID token for a Workspace user;
   audience = ``settings.principal_audience`` / ``ORCA_PRINCIPAL_AUDIENCE`` or, by default,
   ``settings.public_base_url`` (the Cloud Run service URL).

For 2 and 3 the ``hd`` claim must equal ``settings.org_domain`` (personal Google accounts and
service accounts have no/other ``hd`` and are rejected). Roles come from the ``Directory``;
inactive directory users are rejected. Unknown-but-verified org users get ``EMPLOYEE``.

The container is read from ``request.app.state.container``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, OrcaError
from app.domain.enums import Environment, Role
from app.domain.models import Principal
from app.domain.ports import Directory
from app.permissions.directory import normalize_email
from app.permissions.rbac import parse_roles

logger = logging.getLogger(__name__)

DEBUG_USER_HEADER: Final = "X-Orca-Debug-User"
IAP_HEADER: Final = "x-goog-iap-jwt-assertion"
_DEBUG_ENVIRONMENTS: Final = frozenset({Environment.LOCAL, Environment.TEST})


@runtime_checkable
class PrincipalTokenVerifier(Protocol):
    async def verify_user_id_token(self, token: str, *, audiences: Sequence[str]
                                   ) -> dict[str, Any]: ...

    async def verify_iap_assertion(self, assertion: str, *, audience: str
                                   ) -> dict[str, Any]: ...


def debug_auth_allowed(settings: Settings) -> bool:
    """The debug header is honoured only in local/test environments."""
    return settings.environment in _DEBUG_ENVIRONMENTS


def _setting_or_env(settings: Settings, attr: str, env: str,
                    environ: Mapping[str, str] | None = None) -> str | None:
    value = getattr(settings, attr, None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raw = (environ if environ is not None else os.environ).get(env, "").strip()
    return raw or None


def iap_audience(settings: Settings) -> str | None:
    return _setting_or_env(settings, "iap_audience", "ORCA_IAP_AUDIENCE")


def principal_audiences(settings: Settings) -> list[str]:
    configured = _setting_or_env(settings, "principal_audience", "ORCA_PRINCIPAL_AUDIENCE")
    if configured:
        return [a.strip() for a in configured.split(",") if a.strip()]
    return [settings.public_base_url.rstrip("/")]


async def _to_principal(email: str, display_name: str | None, directory: Directory,
                        override_roles: frozenset[Role] | None = None) -> Principal:
    normalized = normalize_email(email)
    user = await directory.get_user(normalized)
    if user is not None and not user.active:
        raise AuthenticationError("User is not active")
    if override_roles is not None:
        roles = override_roles
    elif user is not None:
        roles = user.roles
    else:
        roles = frozenset({Role.EMPLOYEE})
    return Principal(
        email=normalized,
        display_name=(user.display_name if user and user.display_name else display_name),
        roles=roles,
    )


def parse_debug_header(value: str) -> tuple[str, frozenset[Role] | None]:
    """``email[;ROLE,ROLE]`` → (email, roles or None). Raises AuthenticationError."""
    email_part, sep, roles_part = value.strip().partition(";")
    email = normalize_email(email_part)
    if not email or email.count("@") != 1 or " " in email:
        raise AuthenticationError("Malformed debug user header")
    if not sep:
        return email, None
    try:
        return email, parse_roles(roles_part)
    except ValueError:
        raise AuthenticationError("Unknown role in debug user header") from None


async def authenticate_request(
    request: Request, *, settings: Settings, directory: Directory, verifier: object
) -> Principal:
    headers = request.headers
    debug_value = headers.get(DEBUG_USER_HEADER)
    if debug_value is not None:
        if not debug_auth_allowed(settings):
            logger.warning("debug auth header refused", extra={"environment": settings.environment})
            raise AuthenticationError("Debug authentication is disabled in this environment")
        email, roles = parse_debug_header(debug_value)
        return await _to_principal(email, None, directory, roles)

    if not isinstance(verifier, PrincipalTokenVerifier):
        raise AuthenticationError("Token authentication is not available")

    iap_assertion = headers.get(IAP_HEADER)
    if iap_assertion:
        audience = iap_audience(settings)
        if not audience:
            raise AuthenticationError("IAP audience is not configured")
        claims = await verifier.verify_iap_assertion(iap_assertion, audience=audience)
        return await _to_principal(str(claims["email"]), None, directory)

    authorization = headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.strip().partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthenticationError("Unsupported authorization scheme")
        claims = await verifier.verify_user_id_token(
            token.strip(), audiences=principal_audiences(settings)
        )
        name = claims.get("name")
        return await _to_principal(str(claims["email"]), name if isinstance(name, str) else None,
                                   directory)

    raise AuthenticationError("Authentication required")


async def get_principal(request: Request) -> Principal:
    """FastAPI dependency returning the authenticated :class:`Principal` (401 otherwise)."""
    cached = getattr(request.state, "principal", None)
    if isinstance(cached, Principal):
        return cached
    container = getattr(request.app.state, "container", None)
    if container is None:
        raise AuthenticationError("Service is not initialised")
    try:
        principal = await authenticate_request(
            request,
            settings=container.settings,
            directory=container.directory,
            verifier=container.request_verifier,
        )
    except AuthenticationError:
        raise
    except OrcaError as exc:  # e.g. WebhookVerificationError subclasses → 401 already
        raise AuthenticationError("Authentication failed") from exc
    request.state.principal = principal
    return principal
