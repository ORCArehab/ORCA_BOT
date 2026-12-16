"""Root test configuration (lead-owned).

Forces safe defaults for every test session: test environment, MOCK mode, delivery off,
mock AI provider. Individual tests construct ``Settings(...)`` explicitly when they need other
modes. No test may reach the network: real-adapter tests must mock HTTP with ``respx``.
"""

from __future__ import annotations

import os

os.environ.setdefault("ORCA_ENVIRONMENT", "test")
os.environ.setdefault("ORCA_MODE", "MOCK")
os.environ.setdefault("ORCA_DELIVERY_ENABLED", "false")
os.environ.setdefault("ORCA_AI_PROVIDER", "mock")
os.environ.setdefault("ORCA_LOG_JSON", "false")
os.environ.setdefault(
    "TEST_DATABASE_URL", "postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test"
)


# ------------------------------------------------------------------------------------------
# Project-wide network guard (lead). Some SDKs (e.g. openai/anthropic) use HTTP stacks that
# respx does not intercept; an earlier run leaked placeholder-key requests to public AI APIs.
# Block DNS resolution for every non-local host for the whole test session. Set
# ORCA_TEST_ALLOW_NETWORK=1 only for deliberate, approved live tests.
# ------------------------------------------------------------------------------------------
import socket

import pytest

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver", "test"}  # noqa: S104
_real_getaddrinfo = socket.getaddrinfo


class ExternalNetworkBlocked(RuntimeError):
    pass


def _guarded_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
    h = host.decode() if isinstance(host, bytes) else host
    if h is None or h in _LOCAL_HOSTS or (isinstance(h, str) and h.endswith(".localhost")):
        return _real_getaddrinfo(host, *args, **kwargs)
    raise ExternalNetworkBlocked(f"external network access blocked in tests: {h}")


@pytest.fixture(autouse=True, scope="session")
def _block_external_network():  # type: ignore[no-untyped-def]
    if os.environ.get("ORCA_TEST_ALLOW_NETWORK") == "1":
        yield
        return
    socket.getaddrinfo = _guarded_getaddrinfo
    try:
        yield
    finally:
        socket.getaddrinfo = _real_getaddrinfo
