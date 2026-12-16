"""Google Meet REST + Workspace Events adapters and the Meet event parser."""

from __future__ import annotations

from app.integrations.google_meet.client import MEET_BASE, GoogleMeetClient, segment_ref
from app.integrations.google_meet.events import parse_workspace_event
from app.integrations.google_meet.workspace_events import (
    EVENTS_BASE,
    MEET_EVENT_TYPES,
    GoogleWorkspaceEventsClient,
)

__all__ = [
    "EVENTS_BASE",
    "MEET_BASE",
    "MEET_EVENT_TYPES",
    "GoogleMeetClient",
    "GoogleWorkspaceEventsClient",
    "parse_workspace_event",
    "segment_ref",
]
