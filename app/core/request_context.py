"""Per-request / per-job correlation context (contextvars, asyncio-safe).

The request id is propagated to logs (``request_id`` field), audit records and error bodies.
When Google Cloud's ``X-Cloud-Trace-Context`` header is present, its trace id is exposed so the
JSON log formatter can emit ``logging.googleapis.com/trace`` for Cloud Logging correlation.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

REQUEST_ID_HEADER = "X-Request-ID"
CLOUD_TRACE_HEADER = "X-Cloud-Trace-Context"

_SAFE_ID = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")
# X-Cloud-Trace-Context: TRACE_ID/SPAN_ID;o=OPTIONS  (TRACE_ID = 32 hex chars)
_TRACE_RE = re.compile(r"^(?P<trace>[0-9a-fA-F]{32})(?:/(?P<span>[0-9]{1,20}))?(?:;o=[01])?$")


@dataclass(frozen=True, slots=True)
class RequestContext:
    request_id: str
    trace_id: str | None = None
    span_id: str | None = None
    job_id: str | None = None


_current: ContextVar[RequestContext | None] = ContextVar("orca_request_context", default=None)


def new_request_id() -> str:
    return uuid.uuid4().hex


def sanitize_request_id(value: str | None) -> str | None:
    """Accept a caller-supplied request id only if it is short and of a safe charset."""
    if value and _SAFE_ID.match(value):
        return value
    return None


def parse_cloud_trace(header: str | None) -> tuple[str | None, str | None]:
    if not header:
        return None, None
    m = _TRACE_RE.match(header.strip())
    if not m:
        return None, None
    return m.group("trace").lower(), m.group("span")


def get_context() -> RequestContext | None:
    return _current.get()


def get_request_id() -> str | None:
    ctx = _current.get()
    return ctx.request_id if ctx else None


def set_context(ctx: RequestContext) -> Token[RequestContext | None]:
    return _current.set(ctx)


def reset_context(token: Token[RequestContext | None]) -> None:
    _current.reset(token)


@contextmanager
def bind_context(
    *, request_id: str | None = None, trace_id: str | None = None, span_id: str | None = None,
    job_id: str | None = None,
) -> Iterator[RequestContext]:
    """Bind a context for the duration of a block (used by the job runner and tests).
    Inherits the current request id / trace when not given."""
    parent = _current.get()
    ctx = RequestContext(
        request_id=request_id or (parent.request_id if parent else new_request_id()),
        trace_id=trace_id or (parent.trace_id if parent else None),
        span_id=span_id or (parent.span_id if parent else None),
        job_id=job_id or (parent.job_id if parent else None),
    )
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)
