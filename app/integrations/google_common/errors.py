"""Google-specific refinements of the shared exception hierarchy.

They subclass ``app.core.exceptions`` types so callers that only know the shared hierarchy
still handle them correctly (e.g. ``GooglePermissionDenied`` *is an* ``AuthorizationError``).
Messages never contain response bodies, tokens or transcript text.
"""

from __future__ import annotations

from app.core.exceptions import AuthorizationError, GoogleAPIError, NotFoundError


class GooglePermissionDenied(AuthorizationError):
    """HTTP 403 (not a rate-limit 403). The bot identity lacks access to the resource."""

    code = "GOOGLE_PERMISSION_DENIED"
    retryable = False


class GoogleNotFound(NotFoundError):
    """HTTP 404 from a Google API."""

    code = "GOOGLE_NOT_FOUND"


class GoogleGone(GoogleAPIError):
    """HTTP 410 (e.g. Calendar sync token invalidated -> full resync required)."""

    code = "GOOGLE_GONE"
    retryable = False


class GoogleConflict(GoogleAPIError):
    """HTTP 409 (e.g. Workspace Events subscription ALREADY_EXISTS)."""

    code = "GOOGLE_CONFLICT"
    retryable = False


class GooglePreconditionFailed(GoogleAPIError):
    """HTTP 412 (etag / If-Match mismatch)."""

    code = "GOOGLE_PRECONDITION_FAILED"


class GoogleBadRequest(GoogleAPIError):
    """HTTP 400 — a programming / request-shape error; never retried."""

    code = "GOOGLE_BAD_REQUEST"
    retryable = False
