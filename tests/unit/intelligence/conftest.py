"""Shared fixtures for AI-layer unit tests (no network, synthetic data only)."""

from __future__ import annotations

import importlib.util
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from ai_test_helpers import FakeSecrets, make_settings

from app.core.clock import FrozenClock
from app.core.config import Settings

_LOADER_PATH = (
    Path(__file__).resolve().parents[2] / "fixtures" / "transcripts" / "loader.py"
)


def _load_loader() -> ModuleType:
    name = "orca_ai_transcript_fixtures"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _LOADER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def transcripts() -> ModuleType:
    return _load_loader()


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(datetime(2027, 1, 11, 18, 0, tzinfo=UTC))


@pytest.fixture
def secrets() -> FakeSecrets:
    return FakeSecrets()


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", None}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard guarantee that AI-layer tests never reach a real provider endpoint."""
    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        if host not in _LOCAL_HOSTS:
            raise OSError(f"network access blocked in AI unit tests (host={host!r})")
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
