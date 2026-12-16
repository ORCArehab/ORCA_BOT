"""Google API error bodies, shaped like the documented JSON error format.

Google REST APIs return::

    {"error": {"code": 403, "message": "...", "status": "PERMISSION_DENIED",
               "errors": [{"domain": "global", "reason": "forbidden", "message": "..."}],
               "details": [...]}}

The legacy ``errors[]`` array is still returned by Calendar/Gmail (discovery-era APIs); the
newer APIs (Meet v2, Workspace Events v1, Chat v1) return ``status`` + ``details``.
"""

from __future__ import annotations

from typing import Any

import httpx

STATUS_BY_CODE = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    409: "ALREADY_EXISTS",
    410: "GONE",
    412: "FAILED_PRECONDITION",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    502: "UNAVAILABLE",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}

REASON_BY_CODE = {
    400: "badRequest",
    401: "authError",
    403: "forbidden",
    404: "notFound",
    409: "conflict",
    410: "fullSyncRequired",
    429: "rateLimitExceeded",
    500: "backendError",
    503: "backendError",
}


def google_error(
    code: int,
    message: str | None = None,
    *,
    status: str | None = None,
    reason: str | None = None,
    domain: str = "global",
    details: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    status = status or STATUS_BY_CODE.get(code, "UNKNOWN")
    message = message or f"Simulated {status}"
    body: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "status": status,
            "errors": [
                {"domain": domain, "reason": reason or REASON_BY_CODE.get(code, "error"),
                 "message": message}
            ],
        }
    }
    if details:
        body["error"]["details"] = details
    hdrs = {"content-type": "application/json; charset=UTF-8"}
    if headers:
        hdrs.update(headers)
    return httpx.Response(code, json=body, headers=hdrs)


def unauthenticated() -> httpx.Response:
    return google_error(
        401,
        "Request had invalid authentication credentials. Expected OAuth 2 access token, "
        "login cookie or other valid authentication credential.",
        reason="authError",
        headers={"www-authenticate": 'Bearer realm="https://accounts.google.com/"'},
    )
