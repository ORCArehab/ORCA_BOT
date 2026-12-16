"""RFC 5322 / MIME construction for Gmail ``users.messages.send`` (``raw`` = base64url)."""

from __future__ import annotations

import base64
from email.headerregistry import Address
from email.message import EmailMessage as MimeMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid

from app.domain.models import EmailMessage
from app.notifications.sanitize import header_safe

IDEMPOTENCY_HEADER = "X-ORCA-Idempotency-Key"


def _address(addr: str, display_name: str | None = None) -> Address:
    if "@" not in addr:
        raise ValueError("invalid email address")
    local, domain = addr.rsplit("@", 1)
    return Address(display_name=display_name or "", username=local, domain=domain)


def build_mime(message: EmailMessage, *, sender_email: str, sender_name: str,
               message_id_domain: str | None = None) -> MimeMessage:
    """multipart/alternative (text/plain first, then text/html), UTF-8 bodies.

    Non-ASCII header text (e.g. the em-dash in the subject) is RFC 2047 encoded by the
    ``email`` package's SMTP policy; CR/LF can never reach a header (``header_safe``).
    """
    mime = MimeMessage(policy=SMTP)
    mime["From"] = _address(sender_email, sender_name)
    mime["To"] = [_address(a) for a in message.to]
    if message.reply_to:
        mime["Reply-To"] = _address(message.reply_to)
    mime["Subject"] = header_safe(message.subject, 400)
    mime["Date"] = formatdate(localtime=False, usegmt=True)
    mime["Message-ID"] = make_msgid(domain=message_id_domain or sender_email.rsplit("@", 1)[1])
    # RFC 3834: suppress vacation auto-replies / loops.
    mime["Auto-Submitted"] = "auto-generated"
    mime[IDEMPOTENCY_HEADER] = header_safe(message.idempotency_key, 128)
    mime.set_content(message.text_body, subtype="plain", charset="utf-8")
    mime.add_alternative(message.html_body, subtype="html", charset="utf-8")
    return mime


def encode_raw(mime: MimeMessage) -> str:
    """base64url of the full RFC 2822 message, as required by the Gmail ``raw`` field."""
    return base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")
