"""Google Calendar adapter (bot calendar sync, RSVP, push channels)."""

from __future__ import annotations

from app.integrations.google_calendar.client import (
    CALENDAR_BASE,
    BotAttendeeMissing,
    GoogleCalendarClient,
)
from app.integrations.google_calendar.normalize import (
    SYNTHETIC_PROPERTY,
    meeting_code_from_uri,
    normalize_event,
)

__all__ = [
    "CALENDAR_BASE",
    "SYNTHETIC_PROPERTY",
    "BotAttendeeMissing",
    "GoogleCalendarClient",
    "meeting_code_from_uri",
    "normalize_event",
]
