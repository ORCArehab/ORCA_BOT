"""Bot-user OAuth credentials (``orcabot@orcarehab.com``) — NOT domain-wide delegation.

The OAuth client id/secret and the bot's long-lived refresh token are stored together as a
JSON document in Secret Manager (``settings.google_oauth_secret_name``)::

    {"client_id": "...", "client_secret": "...", "refresh_token": "...",
     "token_uri": "https://oauth2.googleapis.com/token",          # optional
     "bot_email": "orcabot@orcarehab.com", "scopes": ["..."]}      # optional, informational

Access tokens are cached **in memory only** until shortly before expiry, which is safe for
stateless, horizontally-scaled Cloud Run instances (each instance refreshes independently).
Tokens and secret material are never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.core.exceptions import ConfigurationError, CredentialsExpired, GoogleAPIError
from app.domain.ports import Clock, SecretProvider

logger = logging.getLogger(__name__)

TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - endpoint URL


@dataclass(frozen=True, slots=True)
class OAuthClientSecret:
    client_id: str
    client_secret: str
    refresh_token: str
    token_uri: str = TOKEN_URI
    extra: tuple[tuple[str, Any], ...] = ()

    @classmethod
    def from_json(cls, raw: str) -> OAuthClientSecret:
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ConfigurationError("Bot OAuth secret is not valid JSON") from exc
        if not isinstance(data, dict):
            raise ConfigurationError("Bot OAuth secret must be a JSON object")
        missing = [k for k in ("client_id", "client_secret", "refresh_token")
                   if not isinstance(data.get(k), str) or not data.get(k)]
        if missing:
            raise ConfigurationError(f"Bot OAuth secret is missing fields: {', '.join(missing)}")
        token_uri = data.get("token_uri") or TOKEN_URI
        if token_uri != TOKEN_URI and not str(token_uri).startswith("https://oauth2.googleapis.com/"):
            raise ConfigurationError("Bot OAuth secret token_uri must be a Google endpoint")
        extra = tuple(
            (k, v) for k, v in data.items()
            if k not in ("client_id", "client_secret", "refresh_token", "token_uri")
        )
        return cls(data["client_id"], data["client_secret"], data["refresh_token"],
                   str(token_uri), extra)

    def to_json(self) -> str:
        doc: dict[str, Any] = dict(self.extra)
        doc.update(client_id=self.client_id, client_secret=self.client_secret,
                   refresh_token=self.refresh_token, token_uri=self.token_uri)
        return json.dumps(doc, sort_keys=True)


class BotCredentialsProvider:
    """``GoogleCredentialsProvider`` backed by a refresh token in Secret Manager."""

    def __init__(
        self,
        *,
        secrets: SecretProvider,
        secret_name: str,
        http: httpx.AsyncClient,
        clock: Clock,
        refresh_margin_seconds: int = 300,
        max_attempts: int = 3,
        timeout: float = 20.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._sleep = sleep
        self._secrets = secrets
        self._secret_name = secret_name
        self._http = http
        self._clock = clock
        self._margin = timedelta(seconds=refresh_margin_seconds)
        self._max_attempts = max_attempts
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._expires_at: datetime | None = None
        self._client: OAuthClientSecret | None = None

    def invalidate(self) -> None:
        """Drop the cached access token (called by GoogleApiClient after a 401)."""
        self._token = None
        self._expires_at = None
        self._client = None  # re-read the secret too: it may have been rotated by an operator

    async def get_access_token(self) -> str:
        if self._valid():
            assert self._token is not None
            return self._token
        async with self._lock:
            if self._valid():
                assert self._token is not None
                return self._token
            await self._refresh()
            assert self._token is not None
            return self._token

    # ------------------------------------------------------------------ internals
    def _valid(self) -> bool:
        return (
            self._token is not None
            and self._expires_at is not None
            and self._clock.now() < self._expires_at - self._margin
        )

    async def _load_client(self) -> OAuthClientSecret:
        if self._client is None:
            raw = await self._secrets.get_secret(self._secret_name)
            self._client = OAuthClientSecret.from_json(raw)
        return self._client

    async def _refresh(self) -> None:
        client = await self._load_client()
        form = {
            "grant_type": "refresh_token",
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "refresh_token": client.refresh_token,
        }
        last_status: int | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = await self._http.post(client.token_uri, data=form, timeout=self._timeout)
            except httpx.TransportError as exc:
                logger.warning("oauth_refresh_transport_error",
                               extra={"attempt": attempt, "error_type": type(exc).__name__})
                if attempt == self._max_attempts:
                    raise GoogleAPIError("OAuth token endpoint unreachable") from exc
                await self._sleep(min(2.0**attempt, 10.0) * 0.1)
                continue
            last_status = resp.status_code
            if resp.status_code == 200:
                await self._accept(resp, client)
                return
            error = _oauth_error(resp)
            if error == "invalid_grant":
                logger.error("oauth_refresh_invalid_grant")
                self._client = None
                raise CredentialsExpired(
                    "Bot refresh token is invalid, expired or revoked; re-run "
                    "scripts/authorize_bot.py"
                )
            if error in ("invalid_client", "unauthorized_client"):
                logger.error("oauth_refresh_client_rejected", extra={"error": error})
                raise ConfigurationError(f"OAuth client rejected by Google ({error})")
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self._max_attempts:
                logger.warning("oauth_refresh_retry",
                               extra={"attempt": attempt, "status": resp.status_code})
                await self._sleep(min(2.0**attempt, 10.0) * 0.1)
                continue
            break
        raise GoogleAPIError(f"OAuth token refresh failed (HTTP {last_status})")

    async def _accept(self, resp: httpx.Response, client: OAuthClientSecret) -> None:
        try:
            body = resp.json()
        except ValueError as exc:
            raise GoogleAPIError("OAuth token endpoint returned non-JSON") from exc
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise GoogleAPIError("OAuth token endpoint returned no access_token")
        try:
            expires_in = int(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            expires_in = 3600
        self._token = token
        self._expires_at = self._clock.now() + timedelta(seconds=max(expires_in, 0))
        new_refresh = body.get("refresh_token")
        if isinstance(new_refresh, str) and new_refresh and new_refresh != client.refresh_token:
            rotated = OAuthClientSecret(client.client_id, client.client_secret, new_refresh,
                                        client.token_uri, client.extra)
            # Persist first, then use: if persisting fails we still hold a working token.
            try:
                await self._secrets.set_secret(self._secret_name, rotated.to_json())
                self._client = rotated
                logger.info("oauth_refresh_token_rotated")
            except Exception:  # never lose the in-memory token over a secret write failure
                logger.exception("oauth_refresh_token_rotation_persist_failed")
                self._client = rotated
        logger.info("oauth_access_token_refreshed", extra={"expires_in": expires_in})


def _oauth_error(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return str(body["error"])
    return None


class StaticCredentialsProvider:
    """Fixed token provider (tests / local experiments only; never used by the factory)."""

    def __init__(self, token: str = "test-token") -> None:  # noqa: S107 - placeholder
        self._token = token
        self.invalidations = 0

    async def get_access_token(self) -> str:
        return self._token

    def invalidate(self) -> None:
        self.invalidations += 1
