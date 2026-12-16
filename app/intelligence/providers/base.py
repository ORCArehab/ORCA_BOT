"""Shared provider plumbing: bounded retries with backoff, error mapping, output parsing.

Error mapping (provider SDK exception -> ``app.core.exceptions``):

* timeouts (asyncio / httpx / SDK ``*Timeout*``)            -> ``AITimeout`` (retryable)
* HTTP 429 / 408 / 409 / 5xx / 529, connection errors       -> ``AIProviderError`` (retryable)
* other 4xx (auth, bad request, permission, not found)      -> ``AIProviderError`` (NOT retryable)
* output not valid JSON / not matching schema / truncated   -> ``AIOutputValidationError``

Exception messages never include request/response content: only provider name, HTTP status
and exception class name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout, OrcaError
from app.domain.models import TokenUsage

logger = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[None]]

_TRANSIENT_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
_jitter = random.SystemRandom()


def _status_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:  # pragma: no cover - exotic header containers
        return None
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


def map_provider_error(exc: BaseException, provider: str) -> OrcaError:
    """Translate any SDK / transport exception into the ORCA exception hierarchy."""
    if isinstance(exc, AIProviderError):
        return exc
    if isinstance(exc, OrcaError):
        return exc
    name = type(exc).__name__
    if isinstance(exc, TimeoutError | httpx.TimeoutException) or "Timeout" in name:
        return AITimeout(f"{provider}: request timed out ({name})")
    status = _status_of(exc)
    if status is not None:
        err = AIProviderError(
            f"{provider}: request failed (status={status}, type={name})",
            retry_after_seconds=_retry_after(exc) if status == 429 else None,
        )
        if status not in _TRANSIENT_STATUS:
            err.retryable = False
        return err
    if isinstance(exc, httpx.TransportError) or "Connection" in name:
        return AIProviderError(f"{provider}: connection error ({name})")
    err = AIProviderError(f"{provider}: unexpected error ({name})")
    err.retryable = False
    return err


def is_transient(err: OrcaError) -> bool:
    if isinstance(err, AIOutputValidationError):
        return False
    return isinstance(err, AIProviderError) and bool(err.retryable)


async def call_with_retries[R](
    fn: Callable[[], Awaitable[R]],
    *,
    provider: str,
    timeout_seconds: float,
    max_retries: int,
    sleep: Sleep = asyncio.sleep,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
) -> R:
    """Run ``fn`` with an overall per-attempt timeout and bounded retries on transient errors."""
    attempt = 0
    while True:
        try:
            return await asyncio.wait_for(fn(), timeout=timeout_seconds)
        except Exception as exc:
            err = map_provider_error(exc, provider)
            if not is_transient(err) or attempt >= max_retries:
                logger.warning(
                    "ai provider call failed",
                    extra={"provider": provider, "attempt": attempt + 1,
                           "error_code": err.code, "retryable": err.retryable},
                )
                raise err from None  # drop SDK cause: its message may echo payloads
            delay = min(base_delay * (2**attempt), max_delay)
            if err.retry_after_seconds is not None:
                delay = min(max(delay, err.retry_after_seconds), max_delay)
            delay += _jitter.uniform(0, delay * 0.25)
            logger.info(
                "ai provider transient error; retrying",
                extra={"provider": provider, "attempt": attempt + 1, "error_code": err.code,
                       "delay_seconds": round(delay, 2)},
            )
            attempt += 1
            await sleep(delay)


def parse_structured[S: BaseModel](raw: str | dict[str, Any] | None, schema: type[S]) -> S:
    """Validate raw model output (JSON text or already-decoded object) against ``schema``.

    Raises AIOutputValidationError with a content-free message.
    """
    if raw is None:
        raise AIOutputValidationError("empty model output")
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise AIOutputValidationError("empty model output")
        fenced = _FENCE.match(text)
        if fenced:
            text = fenced.group(1)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AIOutputValidationError(
                f"output is not valid JSON (line {exc.lineno}, col {exc.colno})"
            ) from None
    if not isinstance(data, dict):
        raise AIOutputValidationError("output JSON is not an object")
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        raise AIOutputValidationError(
            f"output does not match schema ({exc.error_count()} errors)"
        ) from None


def attach_usage(exc: BaseException, usage: TokenUsage) -> None:
    """Attach billed token usage to an output-validation error so cost is still tracked."""
    exc.usage = usage  # type: ignore[attr-defined]


def usage_of(exc: BaseException) -> TokenUsage | None:
    value = getattr(exc, "usage", None)
    return value if isinstance(value, TokenUsage) else None


def safe_int(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0
