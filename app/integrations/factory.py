"""Workspace adapter factory (ARCHITECTURE §8): ``build_workspace`` -> ``WorkspaceBundle``.

* ``mode == MOCK`` -> everything is backed by one in-memory ``MockWorkspace`` (no network).
* any other mode -> real httpx adapters with bot-user OAuth. Mutating calls (respond, watch,
  create/renew subscription) are additionally guarded by the mode's ``Capabilities`` and
  raise ``ModeViolation`` when forbidden (defence in depth).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.domain.enums import OperatingMode
from app.domain.modes import capabilities_for
from app.domain.ports import (
    CalendarClient,
    Clock,
    DocsClient,
    GoogleCredentialsProvider,
    MeetClient,
    SecretProvider,
    TranscriptService,
    WorkspaceEventsClient,
)
from app.integrations.google_auth.credentials import BotCredentialsProvider
from app.integrations.google_calendar.client import GoogleCalendarClient
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_docs.client import GoogleDocsClient
from app.integrations.google_meet.client import GoogleMeetClient
from app.integrations.google_meet.workspace_events import GoogleWorkspaceEventsClient
from app.integrations.mock_workspace import MockWorkspace
from app.integrations.transcripts import DefaultTranscriptService


@dataclass(frozen=True, slots=True)
class WorkspaceBundle:
    credentials: GoogleCredentialsProvider
    calendar: CalendarClient
    meet: MeetClient
    docs: DocsClient
    workspace_events: WorkspaceEventsClient
    transcripts: TranscriptService
    mock: MockWorkspace | None


def build_workspace(
    settings: Settings,
    *,
    secrets: SecretProvider,
    clock: Clock,
    http: httpx.AsyncClient,
) -> WorkspaceBundle:
    if settings.mode == OperatingMode.MOCK:
        mock = MockWorkspace(clock=clock, bot_email=settings.bot_email.lower(),
                             pubsub_topic=settings.workspace_events_topic)
        return WorkspaceBundle(
            credentials=mock, calendar=mock, meet=mock, docs=mock, workspace_events=mock,
            transcripts=DefaultTranscriptService(calendar=mock, meet=mock, docs=mock,
                                                 clock=clock),
            mock=mock,
        )

    caps = capabilities_for(settings.mode)
    if not caps.use_real_google:
        raise ConfigurationError(f"Mode {settings.mode} does not allow real Google access")
    if not settings.google_oauth_secret_name or "PROJECT" in settings.google_oauth_secret_name:
        raise ConfigurationError("ORCA_GOOGLE_OAUTH_SECRET_NAME must name a real secret")

    credentials = BotCredentialsProvider(
        secrets=secrets, secret_name=settings.google_oauth_secret_name, http=http, clock=clock,
    )
    api = GoogleApiClient(http, credentials)
    calendar = GoogleCalendarClient(api, bot_email=settings.bot_email, clock=clock,
                                    calendar_id=settings.calendar_id, capabilities=caps)
    meet = GoogleMeetClient(api)
    docs = GoogleDocsClient(api)
    events = GoogleWorkspaceEventsClient(api, capabilities=caps)
    return WorkspaceBundle(
        credentials=credentials,
        calendar=calendar,
        meet=meet,
        docs=docs,
        workspace_events=events,
        transcripts=DefaultTranscriptService(calendar=calendar, meet=meet, docs=docs,
                                             clock=clock),
        mock=None,
    )
