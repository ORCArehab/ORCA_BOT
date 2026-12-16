"""Gmail adapter: sends as the bot *user* ``ORCA AI <orcabot@orcarehab.com>``.

Identity: the bot Workspace user's OAuth access token (``GoogleCredentialsProvider``, Agent 2).
The only Gmail scope this adapter needs is ``https://www.googleapis.com/auth/gmail.send``.

API: ``POST https://gmail.googleapis.com/gmail/v1/users/me/messages/send`` with JSON body
``{"raw": base64url(RFC 2822 message)}`` (verified against developers.google.com, Dec 2026).
Gmail has no idempotency API: the ``X-ORCA-Idempotency-Key`` header is for tracing/operators;
duplicate prevention is done by the delivery table (unique key + claim), see ARCHITECTURE §6.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

import httpx

from app.core.exceptions import ModeViolation, PermanentDeliveryError
from app.domain.models import DeliveryResult, EmailMessage
from app.domain.ports import GoogleCredentialsProvider
from app.integrations.gmail.mime import build_mime, encode_raw
from app.notifications._http import DEFAULT_TIMEOUT, Sleep, request_with_retries

logger = logging.getLogger(__name__)

GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
MAX_RECIPIENTS = 50


def assert_internal_recipients(addresses: Iterable[str], internal_domains: set[str]) -> None:
    """Defence in depth: refuse ANY recipient outside the organisation's domains.

    Exact domain match (case-insensitive) — subdomains and look-alikes are rejected.
    """
    allowed = {d.lower().strip() for d in internal_domains if d.strip()}
    if not allowed:
        raise PermanentDeliveryError("no internal domains configured; refusing to send")
    for addr in addresses:
        a = addr.strip()
        if a.count("@") != 1 or any(c in a for c in " ,;<>\"'\r\n\t"):
            raise PermanentDeliveryError("malformed recipient address; refusing to send")
        domain = a.rsplit("@", 1)[1].lower()
        if domain not in allowed:
            raise PermanentDeliveryError("external recipient blocked; refusing to send")


class GmailSender:
    """Implements :class:`app.domain.ports.EmailSender`."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        credentials: GoogleCredentialsProvider,
        *,
        sender_email: str,
        sender_name: str,
        internal_domains: set[str],
        external_delivery: bool,
        delivery_enabled: bool,
        max_retries: int = 2,
        sleep: Sleep | None = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        self._http = http
        self._credentials = credentials
        self._sender_email = sender_email
        self._sender_name = sender_name
        self._internal_domains = set(internal_domains)
        # Defence in depth: refuse to send when the mode / master switch forbids delivery.
        self._may_send = external_delivery and delivery_enabled
        self._max_retries = max_retries
        self._sleep: Sleep = sleep or asyncio.sleep
        self._timeout = timeout

    async def send(self, message: EmailMessage) -> DeliveryResult:
        if not self._may_send:
            raise ModeViolation("external delivery is disabled; email send refused")
        if not message.to:
            raise PermanentDeliveryError("email has no recipients")
        if len(message.to) > MAX_RECIPIENTS:
            raise PermanentDeliveryError("too many recipients")
        # Checked immediately before the network call, independent of upstream policy.
        assert_internal_recipients(message.to, self._internal_domains)
        assert_internal_recipients([self._sender_email], self._internal_domains)
        if message.reply_to:
            assert_internal_recipients([message.reply_to], self._internal_domains)

        try:
            mime = build_mime(message, sender_email=self._sender_email,
                              sender_name=self._sender_name)
        except ValueError as exc:
            raise PermanentDeliveryError("message could not be encoded") from exc
        body = {"raw": encode_raw(mime)}

        async def _call() -> httpx.Response:
            token = await self._credentials.get_access_token()
            resp = await self._http.post(
                GMAIL_SEND_URL,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=self._timeout,
            )
            if resp.status_code == 401:
                # Drop a cached/stale access token (BotCredentialsProvider.invalidate, A2) so the
                # durable retry refreshes it. 401 itself maps to a retryable DeliveryError.
                invalidate = getattr(self._credentials, "invalidate", None)
                if callable(invalidate):
                    invalidate()
            return resp

        resp = await request_with_retries(
            _call, api="gmail.users.messages.send", max_retries=self._max_retries,
            retry_server_errors=False, sleep=self._sleep,
        )
        msg_id: str | None = None
        try:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("id"), str):
                msg_id = data["id"]
        except ValueError:
            msg_id = None
        logger.info("gmail message sent",
                    extra={"recipient_count": len(message.to), "provider_message_id": msg_id})
        return DeliveryResult(provider_message_id=msg_id)
