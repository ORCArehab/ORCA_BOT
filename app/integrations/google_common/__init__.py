"""Shared Google REST plumbing: authenticated client, retries, error translation."""

from __future__ import annotations

from app.integrations.google_common.client import GoogleApiClient, RefreshableCredentials
from app.integrations.google_common.errors import (
    GoogleBadRequest,
    GoogleConflict,
    GoogleGone,
    GoogleNotFound,
    GooglePermissionDenied,
    GooglePreconditionFailed,
)

__all__ = [
    "GoogleApiClient",
    "GoogleBadRequest",
    "GoogleConflict",
    "GoogleGone",
    "GoogleNotFound",
    "GooglePermissionDenied",
    "GooglePreconditionFailed",
    "RefreshableCredentials",
]
