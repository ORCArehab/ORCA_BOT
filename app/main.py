"""FastAPI application factory (ARCHITECTURE §7/§8).

``create_app(settings=None, container=None)``:
* configures structured logging;
* installs the request-context middleware and centralized exception handlers;
* mounts A1 routes plus the routers owned by other agents (``app.webhooks.router`` from A2,
  ``app.api.routes.chat_app.router`` from A5) in ONE place: ``_mount_external_routers``.
  In local/test a missing module only logs a warning (parallel development); in
  staging/production it is a startup error;
* builds the container in the lifespan when none was injected and disposes it on shutdown.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from app.api import deps
from app.api.errors import install_exception_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.routes import health, internal, meetings
from app.container import Container, build_container
from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError
from app.core.logging import configure_logging
from app.domain.enums import Environment

logger = logging.getLogger(__name__)

# (module path, attribute) of routers owned by other agents — the single integration point.
EXTERNAL_ROUTERS: tuple[tuple[str, str], ...] = (
    ("app.webhooks", "router"),  # A2: /webhooks/calendar, /webhooks/workspace-events
    ("app.api.routes.chat_app", "router"),  # A5: /chat/events
)


def _strict(settings: Settings) -> bool:
    return settings.environment in (Environment.STAGING, Environment.PRODUCTION)


def _mount_external_routers(app: FastAPI, settings: Settings) -> list[str]:
    mounted: list[str] = []
    for module_path, attr in EXTERNAL_ROUTERS:
        try:
            module = importlib.import_module(module_path)
            router = getattr(module, attr)
            if not isinstance(router, APIRouter):
                raise TypeError(f"{module_path}.{attr} is not an APIRouter")
        except (ImportError, AttributeError, TypeError) as exc:
            if _strict(settings):
                raise ConfigurationError(f"required router {module_path} unavailable") from exc
            logger.warning("optional router not mounted (module unavailable)",
                           extra={"router_module": module_path, "error_type": type(exc).__name__})
            continue
        app.include_router(router)
        mounted.append(module_path)
    return mounted


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or (container.settings if container else get_settings())
    configure_logging(level=settings.log_level, json_output=settings.log_json,
                      project_id=settings.gcp_project_id, service_name=settings.service_name)
    # Security configuration guard (A6): fatal in staging/production, warnings locally.
    from app.security.config_guard import enforce_runtime_security

    enforce_runtime_security(settings)
    if _strict(settings) and not deps.PRINCIPAL_AUTH_AVAILABLE:
        raise ConfigurationError("app.security.auth.get_principal is required")

    owns_container = container is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if app.state.container is None:
            app.state.container = build_container(settings)
        logger.info("ORCA AI started", extra={"mode": str(settings.mode),
                                               "environment": str(settings.environment)})
        try:
            yield
        finally:
            if owns_container and app.state.container is not None:
                await app.state.container.aclose()
                app.state.container = None

    app = FastAPI(
        title="ORCA AI", version="0.1.0", lifespan=lifespan,
        docs_url=None if _strict(settings) else "/docs",
        redoc_url=None, openapi_url=None if _strict(settings) else "/openapi.json",
    )
    app.state.settings = settings
    app.state.container = container
    app.add_middleware(RequestContextMiddleware)
    install_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(internal.router)
    app.include_router(meetings.router)
    app.state.external_routers = _mount_external_routers(app, settings)
    return app
