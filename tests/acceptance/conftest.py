"""Acceptance-test fixtures (Agent 8 — independent QA).

* ``db`` (session): schema recreated in ``orca_test_a8`` from ORM metadata; truncated per test.
* ``no_real_network`` (autouse): any socket connection to a non-loopback address fails, so a
  request that escapes respx can never reach Google, an AI vendor or an SMTP server.
* ``make_harness``: async factory building the real app wired to the Google simulator.
"""

from __future__ import annotations

import contextlib
import socket
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from .simulator.workspace import GoogleWorkspaceSim
from .support.ai import ScriptedProvider
from .support.db import Db
from .support.doubles import PermissiveVerifier, SimDirectory, SimSecretProvider
from .support.harness import Harness, LogCapture, clock_start, make_settings

_ROOT = str(Path(__file__).resolve().parents[2])
if _ROOT not in sys.path:  # package-style test dir: make the project importable
    sys.path.insert(0, _ROOT)

pytestmark = pytest.mark.acceptance

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    blocked: list[Any] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _allowed(sock: socket.socket, address: Any) -> bool:
        if sock.family == getattr(socket, "AF_UNIX", None):
            return True
        host = address[0] if isinstance(address, tuple) else address
        return host in _LOOPBACK

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        if not _allowed(self, address):
            blocked.append(address)
            raise ConnectionRefusedError(f"acceptance tests: real network blocked ({address})")
        return real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if not _allowed(self, address):
            blocked.append(address)
            return 111
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield blocked
    assert not blocked, f"code under test attempted real network connections: {blocked}"


@pytest.fixture(scope="session")
def db() -> Iterator[Db]:
    try:
        import app.database.models  # noqa: F401
    except ModuleNotFoundError as exc:  # pragma: no cover
        pytest.skip(f"implementation module app.database.models not present yet ({exc})")
    d = Db()
    try:
        d.lock_session()
        d.reset_schema()
    except Exception as exc:  # pragma: no cover - environment problem
        pytest.skip(f"acceptance database orca_test_a8 unavailable: {exc}")
    yield d
    d.dispose()


@pytest.fixture(autouse=True)
def _clean_db(request: pytest.FixtureRequest) -> None:
    if "db" in request.fixturenames or "make_harness" in request.fixturenames:
        request.getfixturevalue("db").truncate()


@pytest.fixture
async def make_harness(db: Db) -> AsyncIterator[Callable[..., Any]]:
    """``h = await make_harness(mode="PILOT", script=[...], verifier=..., **settings)``."""
    from app.core.clock import FrozenClock

    created: list[Harness] = []
    routers: list[Any] = []

    async def factory(mode: str = "PILOT", *, script: list[Any] | None = None,
                      provider: ScriptedProvider | None = None,
                      verifier: Any = "permissive", directory: Any = "sim",
                      container_overrides: dict[str, Any] | None = None,
                      start: bool = True, sim: GoogleWorkspaceSim | None = None,
                      clock: Any = None, chat_opt_in: bool = False,
                      **settings_overrides: Any) -> Harness:
        settings = make_settings(mode, **settings_overrides)
        clk = clock or FrozenClock(clock_start())
        s = sim or GoogleWorkspaceSim(clk, bot_email=settings.bot_email)
        if sim is None:
            router = s.mount()
            router.start()
            routers.append(router)
        h = Harness(
            settings=settings, clock=clk, sim=s, db=db,
            provider=provider or ScriptedProvider(script),
            verifier=PermissiveVerifier() if verifier == "permissive" else verifier,
            directory=SimDirectory() if directory == "sim" else directory,
            secrets=SimSecretProvider(settings), logs=LogCapture(),
        )
        h.chat_opt_in = chat_opt_in
        created.append(h)
        if start:
            await h.start(**(container_overrides or {}))
        return h

    yield factory

    for h in created:
        await h.close()
    for r in routers:
        with contextlib.suppress(Exception):
            r.stop()
    unhandled = [u for h in created for u in h.sim.unhandled]
    assert not unhandled, ("application called Google endpoints the simulator does not "
                           f"implement (or non-Google hosts): {unhandled}")
