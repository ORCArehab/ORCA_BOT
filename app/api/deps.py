"""FastAPI dependencies shared by A1 routes.

``principal_dependency`` resolves to ``app.security.auth.get_principal`` (A6) when that module
is importable. Before A6 is integrated it falls back to a dependency that always fails closed
(401); ``create_app`` refuses to start in staging/production in that case.
Tests override it with ``app.dependency_overrides[principal_dependency]``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import Request

from app.container import Container
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ConfigurationError
from app.domain.models import Principal

logger = logging.getLogger(__name__)


def get_container(request: Request) -> Container:
    container = getattr(request.app.state, "container", None)
    if container is None:
        raise ConfigurationError("application container is not initialised")
    return container  # type: ignore[no-any-return]


async def _principal_unavailable() -> Principal:
    logger.error("principal authentication requested but app.security.auth is unavailable")
    raise AuthenticationError("authentication is not configured")


def _resolve_principal_dependency() -> Callable[..., Any]:
    try:
        from app.security.auth import get_principal
    except ImportError:
        return _principal_unavailable
    return get_principal


principal_dependency: Callable[..., Any] = _resolve_principal_dependency()
PRINCIPAL_AUTH_AVAILABLE = principal_dependency is not _principal_unavailable


def _accounts(values: Sequence[str]) -> list[str]:
    return [v for v in values if v]


def tasks_callers(settings: Settings) -> list[str]:
    return _accounts([settings.tasks_invoker_service_account])


def scheduler_callers(settings: Settings) -> list[str]:
    return _accounts([settings.scheduler_service_account])


def service_caller(allowed: Callable[[Settings], list[str]]) -> Callable[..., Any]:
    """Dependency factory: verify a Google-signed OIDC bearer from an allowed service account
    (Cloud Tasks / Cloud Scheduler) via the A6 RequestVerifier. Returns the caller email."""

    async def _verify(request: Request) -> str:
        c = get_container(request)
        return await c.request_verifier.verify_google_oidc(
            request.headers.get("authorization"),
            allowed_service_accounts=allowed(c.settings),
        )

    return _verify
