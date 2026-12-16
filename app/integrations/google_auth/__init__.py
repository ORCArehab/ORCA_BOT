"""Bot-user OAuth credentials provider."""

from __future__ import annotations

from app.integrations.google_auth.credentials import (
    TOKEN_URI,
    BotCredentialsProvider,
    OAuthClientSecret,
    StaticCredentialsProvider,
)
from app.integrations.google_auth.scopes import BOT_SCOPES, SCOPE_MEET_READONLY

__all__ = [
    "BOT_SCOPES",
    "SCOPE_MEET_READONLY",
    "TOKEN_URI",
    "BotCredentialsProvider",
    "OAuthClientSecret",
    "StaticCredentialsProvider",
]
