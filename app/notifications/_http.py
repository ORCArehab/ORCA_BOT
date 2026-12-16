"""HTTP error mapping shared by the Gmail and Google Chat adapters.

Mapping (no response bodies are ever logged or put in exception messages — they may echo
message content):

* 429, and 403 with a rate-limit/quota reason (rateLimitExceeded, userRateLimitExceeded,
  dailyLimitExceeded, quotaExceeded) -> :class:`RateLimited` (retryable, honours
  ``Retry-After``)
* 5xx / 408          -> :class:`DeliveryError` (retryable)
* 401                -> :class:`DeliveryError` (retryable: access token refreshed next attempt)
* other 4xx          -> :class:`PermanentDeliveryError` (never retried)
* network / timeout  -> :class:`DeliveryError` (retryable)
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

import httpx

from app.core.exceptions import DeliveryError, PermanentDeliveryError, RateLimited

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=5.0)

Sleep = Callable[[float], Awaitable[None]]


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return None


def _google_reason(resp: httpx.Response) -> str:
    """Only the machine-readable status/reason (never the message text)."""
    try:
        err = resp.json().get("error", {})
    except (json.JSONDecodeError, ValueError, AttributeError):
        return ""
    if not isinstance(err, dict):
        return ""
    status = err.get("status")
    reason = ""
    errors = err.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = str(errors[0].get("reason") or "")
    return ":".join(str(p) for p in (status, reason) if p)


# Google returns some quota / rate limits as 403 with these reasons: retryable, not permanent.
RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded",
                                "dailyLimitExceeded", "quotaExceeded"})


def is_rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    reason = _google_reason(resp).rsplit(":", 1)[-1]
    return reason in RATE_LIMIT_REASONS


def raise_for_delivery_status(resp: httpx.Response, *, api: str) -> None:
    code = resp.status_code
    if code < 400:
        return
    reason = _google_reason(resp)
    msg = f"{api} HTTP {code}" + (f" {reason}" if reason else "")
    if is_rate_limited(resp):
        raise RateLimited(msg, retry_after_seconds=_retry_after(resp))
    if code >= 500 or code in (401, 408):
        raise DeliveryError(msg, retry_after_seconds=_retry_after(resp))
    raise PermanentDeliveryError(msg)


async def request_with_retries(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    api: str,
    max_retries: int,
    retry_server_errors: bool,
    sleep: Sleep = asyncio.sleep,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
) -> httpx.Response:
    """Run ``send`` with bounded in-process retries.

    ``retry_server_errors`` must be False for non-idempotent calls (Gmail send): a 5xx may be
    returned after the provider accepted the message, so only 429 (definitely not accepted)
    and connection-establishment failures are retried in-process; everything else is left to
    the durable delivery retry (with operator review for ambiguous email outcomes).
    """
    attempt = 0
    while True:
        delay: float | None = None
        try:
            resp = await send()
        except httpx.ConnectError as exc:  # request never reached the server
            if attempt >= max_retries:
                raise DeliveryError(f"{api} connection failed") from exc
        except httpx.TimeoutException as exc:
            # Outcome unknown (may have been accepted) -> only retry idempotent calls here.
            if not retry_server_errors or attempt >= max_retries:
                raise DeliveryError(f"{api} timed out") from exc
        except httpx.HTTPError as exc:
            raise DeliveryError(f"{api} transport error") from exc
        else:
            retryable_here = is_rate_limited(resp) or (
                retry_server_errors and resp.status_code >= 500
            )
            if not retryable_here or attempt >= max_retries:
                raise_for_delivery_status(resp, api=api)
                return resp
            delay = _retry_after(resp)
        if delay is None:
            delay = base_delay * (2 ** attempt)
        attempt += 1
        logger.info("delivery call retry", extra={"api": api, "attempt": attempt})
        await sleep(min(delay, max_delay))
