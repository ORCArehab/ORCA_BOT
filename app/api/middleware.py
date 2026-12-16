"""Pure-ASGI middleware binding a request id (and Cloud Trace id) to the context."""

from __future__ import annotations

import logging

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import GENERIC_5XX, error_body
from app.core.request_context import (
    CLOUD_TRACE_HEADER,
    REQUEST_ID_HEADER,
    RequestContext,
    new_request_id,
    parse_cloud_trace,
    reset_context,
    sanitize_request_id,
    set_context,
)

logger = logging.getLogger(__name__)


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        trace_id, span_id = parse_cloud_trace(headers.get(CLOUD_TRACE_HEADER.lower()))
        request_id = (sanitize_request_id(headers.get(REQUEST_ID_HEADER.lower()))
                      or trace_id or new_request_id())
        token = set_context(RequestContext(request_id=request_id, trace_id=trace_id,
                                           span_id=span_id))

        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # Handle here (inside the request context) so the generic 500 body and the
            # X-Request-ID header carry the correlation id; never leak exception text.
            if started:
                raise
            logger.error("unhandled exception", exc_info=exc,
                         extra={"path": scope.get("path"), "error_type": type(exc).__name__})
            response = JSONResponse(error_body("INTERNAL_ERROR", GENERIC_5XX), status_code=500)
            await response(scope, receive, send_wrapper)
        finally:
            reset_context(token)
