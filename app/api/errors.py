"""Centralized exception handlers → ``{"error": {"code", "message", "request_id"}}``.

* ``OrcaError`` → its ``http_status``; 4xx keep the (non-sensitive, by contract) message,
  5xx get a generic message so internals never leak.
* Request validation → 422 with field locations/types only (never the submitted values).
* Anything else → 500 ``INTERNAL_ERROR`` with a generic message; details only in logs.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.exceptions import OrcaError, RateLimited
from app.core.request_context import get_request_id

logger = logging.getLogger(__name__)

GENERIC_5XX = "The service could not complete the request."


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "message": message, "request_id": get_request_id()}
    body.update(extra)
    return {"error": body}


async def orca_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, OrcaError)
    status = int(exc.http_status)
    message = exc.message if status < 500 else GENERIC_5XX
    log = logger.warning if status < 500 else logger.error
    log("request failed", extra={"error_code": exc.code, "status": status,
                                 "path": request.url.path})
    headers: dict[str, str] = {}
    if isinstance(exc, RateLimited) and exc.retry_after_seconds:
        headers["Retry-After"] = str(int(exc.retry_after_seconds))
    return JSONResponse(error_body(exc.code, message), status_code=status, headers=headers)


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = [{"loc": list(e.get("loc", ())), "type": e.get("type"), "msg": e.get("msg")}
               for e in exc.errors()]
    return JSONResponse(error_body("VALIDATION_ERROR", "Invalid request.", details=details),
                        status_code=422)


async def http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code,
                                                             f"HTTP_{exc.status_code}")
    message = str(exc.detail) if exc.status_code < 500 else GENERIC_5XX
    return JSONResponse(error_body(code, message), status_code=exc.status_code,
                        headers=getattr(exc, "headers", None))


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled exception", exc_info=exc, extra={"path": request.url.path,
                                                             "error_type": type(exc).__name__})
    return JSONResponse(error_body("INTERNAL_ERROR", GENERIC_5XX), status_code=500)


def install_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(OrcaError, orca_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
