"""Gmail integration (bot user identity, gmail.send scope only)."""

from app.integrations.gmail.sender import GMAIL_SEND_SCOPE, GmailSender, assert_internal_recipients

__all__ = ["GMAIL_SEND_SCOPE", "GmailSender", "assert_internal_recipients"]
