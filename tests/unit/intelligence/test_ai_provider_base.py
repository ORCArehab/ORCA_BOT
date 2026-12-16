from __future__ import annotations

import asyncio

import httpx
import pytest
from ai_test_helpers import no_sleep

from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout
from app.intelligence.providers.base import (
    call_with_retries,
    map_provider_error,
    parse_structured,
)
from app.intelligence.schemas import ReduceOutput


class StatusError(Exception):
    def __init__(self, status: int, retry_after: str | None = None) -> None:
        super().__init__("provider said: <secret transcript text>")
        self.status_code = status
        headers = {"retry-after": retry_after} if retry_after else {}
        self.response = httpx.Response(status, headers=headers)


class APITimeoutError(Exception):
    pass


def test_error_mapping() -> None:
    assert isinstance(map_provider_error(APITimeoutError(), "p"), AITimeout)
    assert isinstance(map_provider_error(httpx.ReadTimeout("t"), "p"), AITimeout)
    rl = map_provider_error(StatusError(429, "7"), "p")
    assert isinstance(rl, AIProviderError)
    assert rl.retryable
    assert rl.retry_after_seconds == 7.0
    assert map_provider_error(StatusError(503), "p").retryable
    assert map_provider_error(StatusError(529), "p").retryable
    bad = map_provider_error(StatusError(400), "p")
    assert not bad.retryable
    assert "secret transcript text" not in bad.message
    assert map_provider_error(httpx.ConnectError("x"), "p").retryable
    assert not map_provider_error(ValueError("boom"), "p").retryable


async def test_retries_transient_then_succeeds() -> None:
    attempts: list[int] = []
    delays: list[float] = []

    async def fn() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise StatusError(503)
        return "ok"

    async def sleep(d: float) -> None:
        delays.append(d)

    out = await call_with_retries(fn, provider="p", timeout_seconds=1, max_retries=2, sleep=sleep)
    assert out == "ok"
    assert len(attempts) == 3
    assert len(delays) == 2
    assert delays[1] > delays[0] * 1.5  # exponential backoff


async def test_retries_are_bounded() -> None:
    attempts: list[int] = []

    async def fn() -> str:
        attempts.append(1)
        raise StatusError(500)

    with pytest.raises(AIProviderError):
        await call_with_retries(fn, provider="p", timeout_seconds=1, max_retries=2,
                                sleep=no_sleep)
    assert len(attempts) == 3


async def test_non_transient_not_retried() -> None:
    attempts: list[int] = []

    async def fn() -> str:
        attempts.append(1)
        raise StatusError(401)

    with pytest.raises(AIProviderError) as ei:
        await call_with_retries(fn, provider="p", timeout_seconds=1, max_retries=5,
                                sleep=no_sleep)
    assert len(attempts) == 1
    assert not ei.value.retryable


async def test_overall_timeout_maps_to_ai_timeout() -> None:
    async def fn() -> str:
        await asyncio.sleep(5)
        return "never"

    with pytest.raises(AITimeout):
        await call_with_retries(fn, provider="p", timeout_seconds=0.01, max_retries=1,
                                sleep=no_sleep)


def test_parse_structured_variants() -> None:
    good = ('{"meeting_title":"t","meeting_purpose":null,"executive_summary":"s",'
            '"discussion_topics":[],"unresolved_questions":[],'
            '"follow_up_recommendations":[],"uncertainties":[]}')
    assert parse_structured(good, ReduceOutput).meeting_title == "t"
    assert parse_structured(f"```json\n{good}\n```", ReduceOutput).executive_summary == "s"
    for bad in ("", "not json", "[1,2]", '{"meeting_title": 3}', None):
        with pytest.raises(AIOutputValidationError) as ei:
            parse_structured(bad, ReduceOutput)
        assert "not json" not in ei.value.message
