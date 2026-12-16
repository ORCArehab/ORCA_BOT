"""OAuth scopes requested for the bot user. See docs/OAUTH_SCOPES.md for justification."""

from __future__ import annotations

SCOPE_OPENID = "openid"
SCOPE_EMAIL = "https://www.googleapis.com/auth/userinfo.email"
SCOPE_CALENDAR_EVENTS = "https://www.googleapis.com/auth/calendar.events"
SCOPE_MEET_READONLY = "https://www.googleapis.com/auth/meetings.space.readonly"
SCOPE_DOCS_READONLY = "https://www.googleapis.com/auth/documents.readonly"
SCOPE_GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"

#: Scopes requested by scripts/authorize_bot.py (single consent for the bot user).
BOT_SCOPES: tuple[str, ...] = (
    SCOPE_OPENID,
    SCOPE_EMAIL,
    SCOPE_CALENDAR_EVENTS,
    SCOPE_MEET_READONLY,
    SCOPE_DOCS_READONLY,
    SCOPE_GMAIL_SEND,
)
