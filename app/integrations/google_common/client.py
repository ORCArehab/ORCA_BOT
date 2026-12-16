"""Shared authenticated HTTP client for Google REST APIs.

Responsibilities (ARCHITECTURE §10):

* bearer auth from a ``GoogleCredentialsProvider``;
* per-request timeouts;
* retries with exponential backoff + full jitter on 429 / 5xx / rate-limit 403 / transport
  errors, honouring ``Retry-After``;
* 401 -> invalidate cached token, refresh once, retry; second 401 -> ``CredentialsExpired``;
* translation of HTTP errors into ``app.core.exceptions`` (+ the Google refinements in
  ``errors.py``).

Response/request bodies are NEVER logged (they can contain transcript text or tokens). Only
method, a sanitized URL path, status and attempt counters are logged.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, runtime_checkable

import httpx

from app.core.exceptions import (
    CredentialsExpired,
    GoogleAPIError,
    RateLimited,
)
from app.domain.ports import GoogleCredentialsProvider
from app.integrations.google_common.errors import (
    GoogleBadRequest,
    GoogleConflict,
    GoogleGone,
    GoogleNotFound,
    GooglePermissionDenied,
    GooglePreconditionFailed,
)

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# Calendar (and other older APIs) signal quota exhaustion with 403 + one of these reasons.
RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "RATE_LIMIT_EXCEEDED"}
)
DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

SleepFn = Callable[[float], Awaitable[None]]


@runtime_checkable
class RefreshableCredentials(Protocol):
    """Optional extension: providers that cache tokens can drop the cache after a 401."""

    def invalidate(self) -> None: ...


def _error_reason(response: httpx.Response) -> str | None:
    """Extract the machine-readable reason/status from a Google error body (never logged)."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    if isinstance(err, dict):
        errors = err.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            reason = errors[0].get("reason")
            if isinstance(reason, str):
                return reason
        details = err.get("details")
        if isinstance(details, list):
            for d in details:
                if isinstance(d, dict) and isinstance(d.get("reason"), str):
                    return str(d["reason"])
        status = err.get("status")
        if isinstance(status, str):
            return status
    elif isinstance(err, str):  # OAuth token endpoint style: {"error": "invalid_grant"}
        return err
    return None


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """``Retry-After`` as delta-seconds or HTTP-date -> seconds (>= 0)."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    ref = now or datetime.now(UTC)
    return max(0.0, (when - ref).total_seconds())


def _safe_path(url: httpx.URL) -> str:
    """URL path without query string (query can contain sync/page tokens)."""
    return f"{url.host}{url.path}"


class GoogleApiClient:
    """Thin authenticated wrapper around ``httpx.AsyncClient`` for Google REST APIs."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        credentials: GoogleCredentialsProvider,
        *,
        max_retries: int = 4,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        max_retry_after: float = 120.0,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        sleep: SleepFn = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._http = http
        self._credentials = credentials
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._max_retry_after = max_retry_after
        self._timeout = timeout
        self._sleep = sleep
        self._rng = rng

    # ------------------------------------------------------------------ public helpers
    async def get_json(self, url: str, *, params: Mapping[str, Any] | None = None,
                       headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        resp = await self.request("GET", url, params=params, headers=headers)
        return _json_obj(resp)

    async def post_json(self, url: str, *, json: Any = None,
                        params: Mapping[str, Any] | None = None,
                        headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        resp = await self.request("POST", url, json=json, params=params, headers=headers)
        return _json_obj(resp)

    async def patch_json(self, url: str, *, json: Any = None,
                         params: Mapping[str, Any] | None = None,
                         headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        resp = await self.request("PATCH", url, json=json, params=params, headers=headers)
        return _json_obj(resp)

    async def delete(self, url: str, *, params: Mapping[str, Any] | None = None) -> None:
        await self.request("DELETE", url, params=params)

    # ------------------------------------------------------------------ core
    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        refreshed = False
        attempt = 0
        while True:
            token = await self._credentials.get_access_token()
            req_headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if headers:
                req_headers.update(headers)
            try:
                response = await self._http.request(
                    method, url, params=params, json=json, headers=req_headers,
                    content=content, timeout=self._timeout,
                )
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise GoogleAPIError(
                        f"Google API transport error after {attempt + 1} attempts: "
                        f"{type(exc).__name__}"
                    ) from exc
                delay = self._backoff(attempt)
                logger.warning(
                    "google_api_transport_retry",
                    extra={"method": method, "attempt": attempt + 1, "delay": delay,
                           "error_type": type(exc).__name__},
                )
                attempt += 1
                await self._sleep(delay)
                continue

            status = response.status_code
            if status < 400:
                return response

            path = _safe_path(response.request.url)
            if status == 401:
                if refreshed or not isinstance(self._credentials, RefreshableCredentials):
                    raise CredentialsExpired(f"Google rejected bot credentials ({path})")
                self._credentials.invalidate()
                refreshed = True
                logger.info("google_api_token_refresh_after_401", extra={"path": path})
                continue

            reason = _error_reason(response)
            rate_limited_403 = status == 403 and reason in RATE_LIMIT_REASONS
            if status in RETRYABLE_STATUS or rate_limited_403:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                if attempt >= self._max_retries:
                    if status == 429 or rate_limited_403:
                        raise RateLimited(
                            f"Google API rate limited ({path})",
                            retry_after_seconds=retry_after,
                        )
                    raise GoogleAPIError(f"Google API HTTP {status} ({path})")
                delay = self._backoff(attempt)
                if retry_after is not None:
                    delay = max(delay, min(retry_after, self._max_retry_after))
                logger.warning(
                    "google_api_retry",
                    extra={"method": method, "path": path, "status": status,
                           "attempt": attempt + 1, "delay": round(delay, 3)},
                )
                attempt += 1
                await self._sleep(delay)
                continue

            logger.info(
                "google_api_error",
                extra={"method": method, "path": path, "status": status, "reason": reason},
            )
            raise _translate(status, reason, path)

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with full jitter: U(0.5, 1.0) * min(max, base * 2^attempt)."""
        cap = min(self._max_delay, self._base_delay * (2**attempt))
        return cap * (0.5 + 0.5 * self._rng())


def _translate(status: int, reason: str | None, path: str) -> Exception:
    suffix = f" ({path}{', ' + reason if reason else ''})"
    if status == 400:
        return GoogleBadRequest(f"Google API bad request{suffix}")
    if status == 403:
        return GooglePermissionDenied(f"Google API permission denied{suffix}")
    if status == 404:
        return GoogleNotFound(f"Google API resource not found{suffix}")
    if status == 409:
        return GoogleConflict(f"Google API conflict{suffix}")
    if status == 410:
        return GoogleGone(f"Google API resource gone{suffix}")
    if status == 412:
        return GooglePreconditionFailed(f"Google API precondition failed{suffix}")
    return GoogleAPIError(f"Google API HTTP {status}{suffix}")


def _json_obj(response: httpx.Response) -> dict[str, Any]:
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError as exc:
        raise GoogleAPIError("Google API returned a non-JSON response") from exc
    if not isinstance(data, dict):
        raise GoogleAPIError("Google API returned an unexpected JSON shape")
    return data
