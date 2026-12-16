"""In-memory senders for MOCK mode and tests. They never touch the network.

Both record every *accepted* message and can be scripted to fail::

    email = MockEmailSender()
    email.fail_next(DeliveryError("boom"), times=2)   # next 2 sends raise
    chat.space_members["spaces/AAA"] = {"alex.rivera@orcarehab.com"}
"""

from __future__ import annotations

from collections import deque

from app.core.exceptions import PermanentDeliveryError
from app.domain.models import ChatMessage, DeliveryResult, EmailMessage


class _Scripted:
    def __init__(self) -> None:
        self._failures: deque[Exception] = deque()
        self.attempts = 0

    def fail_next(self, exc: Exception, *, times: int = 1) -> None:
        for _ in range(times):
            self._failures.append(exc)

    def fail_always(self, exc: Exception) -> None:
        self.fail_next(exc, times=10_000)

    def clear_failures(self) -> None:
        self._failures.clear()

    def _maybe_fail(self) -> None:
        self.attempts += 1
        if self._failures:
            raise self._failures.popleft()


class MockEmailSender(_Scripted):
    """Implements ``EmailSender``. Mirrors the real adapter's external-domain refusal when
    ``internal_domains`` is given (so tests exercise the same defence)."""

    def __init__(self, internal_domains: set[str] | None = None) -> None:
        super().__init__()
        self.sent: list[EmailMessage] = []
        self._internal = {d.lower() for d in internal_domains or set()}

    async def send(self, message: EmailMessage) -> DeliveryResult:
        self._maybe_fail()
        if self._internal:
            for addr in message.to:
                if addr.rsplit("@", 1)[-1].lower() not in self._internal:
                    raise PermanentDeliveryError("external recipient blocked; refusing to send")
        self.sent.append(message)
        return DeliveryResult(provider_message_id=f"mock-email-{len(self.sent)}")

    def sent_to(self, address: str) -> list[EmailMessage]:
        return [m for m in self.sent if address.lower() in (a.lower() for a in m.to)]


class MockChatSender(_Scripted):
    """Implements ``ChatSender``. ``requestId`` dedupe mirrors the Chat API: posting the same
    requestId twice returns the original message and does not create a new one."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: list[ChatMessage] = []
        self.space_members: dict[str, set[str]] = {}
        self.unverifiable_spaces: set[str] = set()
        self._by_request: dict[str, str] = {}

    async def post(self, message: ChatMessage) -> DeliveryResult:
        self._maybe_fail()
        if message.request_id in self._by_request:
            return DeliveryResult(provider_message_id=self._by_request[message.request_id])
        self.posted.append(message)
        name = f"{message.space}/messages/mock-{len(self.posted)}"
        self._by_request[message.request_id] = name
        return DeliveryResult(provider_message_id=name)

    async def list_member_emails(self, space: str) -> frozenset[str]:
        from app.integrations.google_chat.sender import MembershipUnverifiable

        if space in self.unverifiable_spaces or space not in self.space_members:
            raise MembershipUnverifiable("membership unknown (mock)")
        return frozenset(e.lower() for e in self.space_members[space])
