"""Shared fixtures for Workspace adapter tests (no network: respx mocks every request)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest

from app.core.clock import FrozenClock
from app.integrations.google_auth.credentials import StaticCredentialsProvider
from app.integrations.google_common.client import GoogleApiClient

T0 = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


class SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


@pytest.fixture
def sleeper() -> SleepRecorder:
    return SleepRecorder()


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def creds() -> StaticCredentialsProvider:
    return StaticCredentialsProvider("tok-1")


@pytest.fixture
def api(http: httpx.AsyncClient, creds: StaticCredentialsProvider,
        sleeper: SleepRecorder) -> GoogleApiClient:
    return GoogleApiClient(http, creds, sleep=sleeper, rng=lambda: 1.0)
