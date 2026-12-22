"""Future conversational Chat interface — DESIGN + minimal Phase 1 code.

Phase 1 recognises a few intents but answers every one with a safe "not yet available"
message and NEVER retrieves organisation data. The extension points below are how Phase 2
adds real answers without touching the endpoint:

* :class:`ChatCommand` — one handler per intent. ``requires`` lists the per-meeting
  permission each result item needs; a Phase 2 handler MUST filter every meeting/summary it
  returns through ``MeetingPolicy.check_meeting_access(principal, …)`` for the *asking user*
  (never the bot's or the space's access), and must answer in a 1:1 DM only (results are
  personal; a group space may contain people without access).
* :class:`ChatCommandRegistry` — maps :class:`Intent` to a handler; unknown intents fall back to
  :class:`HelpCommand`.
* :func:`parse_intent` — deterministic keyword parsing (no AI). Phase 2 may add an AI intent
  classifier behind the same signature; its output is untrusted and only selects a handler.

Example utterances: "What are my action items?", "Summarize yesterday's meeting.",
"What decisions were made last week?".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from typing import Protocol

from app.domain.enums import MeetingPermission


class Intent(StrEnum):
    MY_ACTION_ITEMS = "MY_ACTION_ITEMS"
    SUMMARIZE_MEETING = "SUMMARIZE_MEETING"
    DECISIONS_IN_PERIOD = "DECISIONS_IN_PERIOD"
    HELP = "HELP"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class DateRange:
    start: date
    end: date  # inclusive


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    intent: Intent
    period: DateRange | None = None


@dataclass(frozen=True, slots=True)
class ChatRequestContext:
    """Built by the endpoint from a VERIFIED Chat interaction event."""

    user_email: str | None  # from event.user.email (Chat-verified request); never from text
    user_name: str | None  # "users/{id}"
    space_name: str | None
    space_type: str | None  # DIRECT_MESSAGE | SPACE | GROUP_CHAT
    today: date


@dataclass(frozen=True, slots=True)
class ChatReply:
    text: str
    private: bool = field(default=True)


NOT_AVAILABLE = (
    "Thanks for asking! Answering questions about meetings in Chat is not available yet. "
    "Approved meeting recaps are delivered to you by email. "
    "(ORCA AI never shares meeting content in Chat without checking who is allowed to see it.)"
)
HELP_TEXT = (
    "Hi, I'm ORCA AI. Today I can send approved meeting recaps. Coming later, you'll be able "
    "to ask things like “What are my action items?”, “Summarize yesterday's "
    "meeting.” or “What decisions were made last week?”. To get a recap, invite "
    "orcabot@orcarehab.com to a Google Meet meeting and turn on transcription (or, when phone "
    "dial-in is enabled, to a Google Meet or RingCentral Video meeting)."
)


class ChatCommand(Protocol):
    intent: Intent
    requires: frozenset[MeetingPermission]

    async def handle(self, cmd: ParsedCommand, ctx: ChatRequestContext) -> ChatReply: ...


class NotYetAvailableCommand:
    """Phase 1 handler: never reads organisation data."""

    def __init__(self, intent: Intent, requires: frozenset[MeetingPermission]) -> None:
        self.intent = intent
        self.requires = requires

    async def handle(self, cmd: ParsedCommand, ctx: ChatRequestContext) -> ChatReply:
        return ChatReply(NOT_AVAILABLE)


class HelpCommand:
    intent = Intent.HELP
    requires: frozenset[MeetingPermission] = frozenset()

    async def handle(self, cmd: ParsedCommand, ctx: ChatRequestContext) -> ChatReply:
        return ChatReply(HELP_TEXT)


class ChatCommandRegistry:
    def __init__(self) -> None:
        self._handlers: dict[Intent, ChatCommand] = {}
        self._fallback: ChatCommand = HelpCommand()

    def register(self, command: ChatCommand) -> None:
        self._handlers[command.intent] = command

    def get(self, intent: Intent) -> ChatCommand:
        return self._handlers.get(intent, self._fallback)

    async def dispatch(self, text: str, ctx: ChatRequestContext) -> ChatReply:
        cmd = parse_intent(text, today=ctx.today)
        if cmd.intent not in (Intent.HELP, Intent.UNKNOWN) and not ctx.user_email:
            return ChatReply("I couldn't verify who you are, so I can't help with that.")
        return await self.get(cmd.intent).handle(cmd, ctx)


def default_registry() -> ChatCommandRegistry:
    reg = ChatCommandRegistry()
    view = frozenset({MeetingPermission.VIEW_SUMMARY})
    for intent in (Intent.MY_ACTION_ITEMS, Intent.SUMMARIZE_MEETING, Intent.DECISIONS_IN_PERIOD):
        reg.register(NotYetAvailableCommand(intent, view))
    reg.register(HelpCommand())
    return reg


_MAX_TEXT = 500
_ACTION_RE = re.compile(r"\b(action items?|to-?dos?|tasks?)\b")
_SUMMARY_RE = re.compile(r"\b(summari[sz]e|summary|recap)\b")
_DECISION_RE = re.compile(r"\bdecisions?\b|\bdecided\b")
_HELP_RE = re.compile(r"^\s*(help|hi|hello|hey|\?)\b")


def _period(text: str, today: date) -> DateRange | None:
    if "yesterday" in text:
        d = today - timedelta(days=1)
        return DateRange(d, d)
    if "today" in text:
        return DateRange(today, today)
    if "last week" in text:
        start_this = today - timedelta(days=today.weekday())
        return DateRange(start_this - timedelta(days=7), start_this - timedelta(days=1))
    if "this week" in text:
        return DateRange(today - timedelta(days=today.weekday()), today)
    return None


def parse_intent(text: str, *, today: date) -> ParsedCommand:
    """Deterministic, bounded keyword parsing. Input is untrusted user text."""
    t = re.sub(r"\s+", " ", (text or "")[:_MAX_TEXT]).strip().lower()
    t = re.sub(r"^@?orca ai\b|^@\S+", "", t).strip()  # leading @mention of the app
    if not t or _HELP_RE.match(t):
        return ParsedCommand(Intent.HELP)
    period = _period(t, today)
    if _ACTION_RE.search(t):
        return ParsedCommand(Intent.MY_ACTION_ITEMS, period)
    if _DECISION_RE.search(t):
        return ParsedCommand(Intent.DECISIONS_IN_PERIOD, period)
    if _SUMMARY_RE.search(t):
        return ParsedCommand(Intent.SUMMARIZE_MEETING, period)
    return ParsedCommand(Intent.UNKNOWN, period)
