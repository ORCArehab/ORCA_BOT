"""In-memory Google Workspace fake used by MOCK mode and tests."""

from __future__ import annotations

from app.integrations.mock_workspace.workspace import (
    DEFAULT_ATTENDEES,
    DEFAULT_ORGANIZER,
    MockWorkspace,
)

__all__ = ["DEFAULT_ATTENDEES", "DEFAULT_ORGANIZER", "MockWorkspace"]
