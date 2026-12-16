"""Liveness / readiness probes."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.deps import get_container
from app.domain.enums import Environment

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])

READINESS_DB_TIMEOUT_SECONDS = 2.0


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness: process is up. No dependencies are touched."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """Readiness: database reachable (``SELECT 1`` with a timeout)."""
    c = get_container(request)
    engine = c.engine
    if engine is None:
        if c.settings.environment in (Environment.LOCAL, Environment.TEST):
            return JSONResponse({"status": "ok", "checks": {"database": "skipped"}})
        return JSONResponse({"status": "unavailable", "checks": {"database": "not_configured"}},
                            status_code=503)
    from sqlalchemy import text

    try:
        async with asyncio.timeout(READINESS_DB_TIMEOUT_SECONDS):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("readiness check failed", extra={"error_type": type(exc).__name__})
        return JSONResponse({"status": "unavailable", "checks": {"database": "error"}},
                            status_code=503)
    return JSONResponse({"status": "ok", "checks": {"database": "ok"}})
