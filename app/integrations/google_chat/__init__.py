"""Google Chat integration (Chat *app* identity, app authentication with chat.bot)."""

from app.integrations.google_chat.auth import CHAT_BOT_SCOPE, AdcChatAppCredentials
from app.integrations.google_chat.sender import (
    DirectoryMemberEmailResolver,
    GoogleChatSender,
    MemberEmailResolver,
    MembershipUnverifiable,
    NullMemberEmailResolver,
    request_id_for,
)

__all__ = [
    "CHAT_BOT_SCOPE",
    "AdcChatAppCredentials",
    "DirectoryMemberEmailResolver",
    "GoogleChatSender",
    "MemberEmailResolver",
    "MembershipUnverifiable",
    "NullMemberEmailResolver",
    "request_id_for",
]
