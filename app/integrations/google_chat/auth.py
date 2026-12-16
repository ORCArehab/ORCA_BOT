"""Chat **app** identity (service account, scope ``chat.bot``) — distinct from the bot user.

The Google Chat app authenticates with *app authentication*: a service account access token
with scope ``https://www.googleapis.com/auth/chat.bot``. On Cloud Run this comes from
Application Default Credentials (the service's runtime service account; the metadata server
issues tokens for the requested scopes). Locally, ``GOOGLE_APPLICATION_CREDENTIALS`` may point at
a key file — keys are discouraged; prefer ADC / impersonation.

The bot *user* (orcabot@orcarehab.com, OAuth refresh token) is never used for Chat posting.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, timedelta
from typing import Any, Protocol

from app.core.clock import SystemClock
from app.core.exceptions import CredentialsExpired, DeliveryError
from app.domain.ports import Clock

CHAT_BOT_SCOPE = "https://www.googleapis.com/auth/chat.bot"


class AccessTokenSource(Protocol):
    async def get_access_token(self) -> str: ...


class AdcChatAppCredentials:
    """Lazily loads ADC with the ``chat.bot`` scope and refreshes in a worker thread.

    ``google.auth`` is synchronous; refresh runs via :func:`asyncio.to_thread` so the event loop
    is never blocked. Tokens are cached until 5 minutes before expiry. Tokens are never logged.
    """

    _SKEW = timedelta(minutes=5)

    def __init__(self, scopes: tuple[str, ...] = (CHAT_BOT_SCOPE,), *,
                 clock: Clock | None = None) -> None:
        self._scopes = scopes
        self._clock: Clock = clock or SystemClock()
        self._creds: Any = None
        self._lock = asyncio.Lock()

    def _load_and_refresh(self) -> Any:
        import google.auth
        import google.auth.exceptions
        from google.auth.transport.requests import Request

        try:
            if self._creds is None:
                creds, _project = google.auth.default(scopes=list(self._scopes))
                self._creds = creds
            self._creds.refresh(Request())
        except google.auth.exceptions.DefaultCredentialsError as exc:
            raise CredentialsExpired("Chat app credentials unavailable (ADC)") from exc
        except google.auth.exceptions.RefreshError as exc:
            raise DeliveryError("Chat app token refresh failed") from exc
        return self._creds

    def _valid(self) -> bool:
        c = self._creds
        if c is None or not getattr(c, "token", None):
            return False
        expiry = getattr(c, "expiry", None)
        if expiry is None:
            return True
        exp = expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)
        return bool(exp - self._SKEW > self._clock.now())

    async def get_access_token(self) -> str:
        async with self._lock:
            if not self._valid():
                await asyncio.to_thread(self._load_and_refresh)
            return str(self._creds.token)
