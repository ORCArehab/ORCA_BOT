"""Boundary data contracts (SHARED CONTRACT — owned by lead orchestrator).

These Pydantic models are what crosses module boundaries: integrations return them,
services consume them, the AI layer produces them, notifications render them.
Integration modules must NOT leak raw Google/OpenAI response dicts past their adapter.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import (
    AttendeeResponse,
    AuditAction,
    Certainty,
    ConferencePlatform,
    DeliveryChannel,
    MeetingState,
    Role,
    Sensitivity,
    TranscriptSourceKind,
)


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --------------------------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------------------------


class Principal(Frozen):
    """An authenticated human caller (Workspace SSO / IAP / Employee Portal)."""

    email: str
    display_name: str | None = None
    roles: frozenset[Role] = frozenset()


class DirectoryUser(Frozen):
    email: str
    display_name: str | None = None
    active: bool = True
    roles: frozenset[Role] = frozenset()
    department: str | None = None


# --------------------------------------------------------------------------------------------
# Google Calendar / Meet (normalized)
# --------------------------------------------------------------------------------------------


class CalendarAttendee(Frozen):
    email: str
    display_name: str | None = None
    response_status: AttendeeResponse = AttendeeResponse.NEEDS_ACTION
    organizer: bool = False
    is_self: bool = False  # True for the bot's own attendee entry
    optional: bool = False
    resource: bool = False  # rooms/resources


class EventAttachment(Frozen):
    file_id: str | None = None
    title: str | None = None
    mime_type: str | None = None
    file_url: str | None = None


class CalendarEvent(Frozen):
    """One concrete calendar event *instance* as seen on the bot's calendar.

    For recurring meetings, each occurrence is a distinct instance with its own ``event_id``
    (``<recurringEventId>_<originalStartTime>``) — the unit of processing is the instance.
    """

    event_id: str
    ical_uid: str
    recurring_event_id: str | None = None
    original_start_time: datetime | None = None
    status: str  # confirmed | tentative | cancelled
    summary: str | None = None
    organizer_email: str | None = None
    creator_email: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    attendees: tuple[CalendarAttendee, ...] = ()
    # Google Meet conference data (None when the event has no Meet link)
    meet_space_name: str | None = None  # "spaces/{id}" when resolved via Meet API
    meeting_code: str | None = None  # e.g. "abc-mnop-xyz"
    meet_uri: str | None = None
    conference_id: str | None = None  # conferenceData.conferenceId
    attachments: tuple[EventAttachment, ...] = ()
    # GOOGLE_MEET, RINGCENTRAL_VIDEO (dial-in only) or None (no supported conference).
    conference_platform: ConferencePlatform | None = None
    # Phone dial-in: Google Meet (conferenceData entryPoints[type=phone]) or RingCentral Video
    # (add-on conferenceData or the invite text). The PIN (Meet PIN / RingCentral Video meeting
    # ID) and password grant entry to the meeting: never log or persist them. Used only by the
    # phone dial-in transcriber.
    dial_in_number: str | None = None  # E.164, e.g. "+16505550123"
    dial_in_pin: str | None = None  # digits only
    dial_in_password: str | None = None  # digits only (RingCentral Video phone password)
    updated: datetime | None = None
    sequence: int = 0
    # Development guard: event carries extended property orca_synthetic=true (shared, so it
    # reaches the bot's calendar copy; private also accepted)
    is_synthetic: bool = False

    @property
    def bot_response(self) -> AttendeeResponse | None:
        for a in self.attendees:
            if a.is_self:
                return a.response_status
        return None


class CalendarSyncResult(Frozen):
    events: tuple[CalendarEvent, ...]
    next_sync_token: str | None
    full_sync_performed: bool = False


class WatchChannel(Frozen):
    channel_id: str
    resource_id: str
    expiration: datetime | None


class ConferenceRecord(Frozen):
    name: str  # "conferenceRecords/{id}"
    space_name: str  # "spaces/{id}"
    start_time: datetime
    end_time: datetime | None = None


class TranscriptRef(Frozen):
    """A pointer to a transcript at its authoritative Google source (stored by default)."""

    source: TranscriptSourceKind
    conference_record_name: str | None = None
    transcript_name: str | None = None  # "conferenceRecords/{c}/transcripts/{t}"
    docs_document_id: str | None = None
    export_uri: str | None = None  # authorized link for humans (Docs)
    state: str | None = None  # Meet transcript state: STARTED | ENDED | FILE_GENERATED
    start_time: datetime | None = None
    end_time: datetime | None = None


class SpeechJob(Frozen):
    """A submitted Speech-to-Text batch job for one call recording."""

    operation_name: str
    audio_uri: str  # gs://... (deleted once transcription finishes)
    output_uri_prefix: str


class SpeechJobStatus(Frozen):
    done: bool
    result_uri: str | None = None  # gs://... JSON result (transcript text: retention-bound)
    error: str | None = None  # machine-readable error summary (no content)


class TranscriptSegment(Frozen):
    ref: str  # stable citation id, e.g. "T0042"
    speaker: str | None = None
    text: str
    start_time: datetime | None = None
    end_time: datetime | None = None


class Transcript(Frozen):
    ref: TranscriptRef
    segments: tuple[TranscriptSegment, ...]
    language: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(f"[{s.ref}] {s.speaker or 'Unknown'}: {s.text}" for s in self.segments)


class WorkspaceEvent(Frozen):
    """A Google Workspace Events API CloudEvent delivered via Pub/Sub push."""

    event_id: str  # ce-id
    event_type: str  # ce-type e.g. google.workspace.meet.transcript.v2.fileGenerated
    subject: str | None = None  # ce-subject e.g. //meet.googleapis.com/spaces/X
    time: datetime | None = None
    source: str | None = None  # ce-source (subscription)
    payload: dict[str, Any] = Field(default_factory=dict)
    pubsub_message_id: str | None = None


class ParsedMeetEvent(Frozen):
    """Normalized Workspace Events (Meet) notification — produced by Agent 2's parser
    ``app.integrations.google_meet.events.parse_workspace_event``."""

    kind: str  # CONFERENCE_STARTED | CONFERENCE_ENDED | TRANSCRIPT_FILE_GENERATED | OTHER
    event_id: str
    space_name: str | None = None
    conference_record_name: str | None = None
    transcript_name: str | None = None
    occurred_at: datetime | None = None


class SubscriptionInfo(Frozen):
    name: str  # "subscriptions/{id}"
    target_resource: str
    event_types: tuple[str, ...]
    expire_time: datetime | None
    state: str | None = None


# --------------------------------------------------------------------------------------------
# AI analysis output (validated structured output)
# --------------------------------------------------------------------------------------------


class TranscriptCitation(Frozen):
    segment_refs: tuple[str, ...] = Field(
        default=(), description="Transcript segment ids (e.g. T0042) supporting the statement"
    )
    quote: str | None = Field(default=None, max_length=400)


class DiscussionTopic(Frozen):
    title: str = Field(max_length=200)
    summary: str = Field(max_length=2000)
    citations: tuple[TranscriptCitation, ...] = ()


class Decision(Frozen):
    description: str = Field(max_length=1000)
    # Only decisions explicitly confirmed in the discussion belong here.
    certainty: Certainty = Certainty.EXPLICIT
    citations: tuple[TranscriptCitation, ...] = ()


class ActionItem(Frozen):
    description: str = Field(max_length=1000)
    assignee_name: str | None = Field(default=None, description="Only if explicitly identified")
    assignee_email: str | None = Field(
        default=None, description="Resolved by the app from attendees; never trusted from AI"
    )
    due_date: date | None = Field(default=None, description="Only if explicitly established")
    due_date_text: str | None = Field(default=None, max_length=200)
    assignment_certainty: Certainty = Certainty.UNCERTAIN
    citations: tuple[TranscriptCitation, ...] = ()


class MeetingAnalysis(Frozen):
    meeting_title: str = Field(max_length=300)
    meeting_purpose: str | None = Field(default=None, max_length=1000)
    executive_summary: str = Field(max_length=4000)
    discussion_topics: tuple[DiscussionTopic, ...] = ()
    decisions: tuple[Decision, ...] = ()
    suggestions: tuple[str, ...] = Field(
        default=(), description="Ideas raised but NOT confirmed as decisions"
    )
    action_items: tuple[ActionItem, ...] = ()
    unresolved_questions: tuple[str, ...] = ()
    follow_up_recommendations: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()


class TokenUsage(Frozen):
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0


class AnalysisResult(Frozen):
    analysis: MeetingAnalysis
    provider: str
    model: str
    prompt_version: str
    usage: TokenUsage
    chunk_count: int = 1
    warnings: tuple[str, ...] = ()  # e.g. dropped unsupported action items


class MeetingContext(Frozen):
    """Trusted, application-derived facts about a meeting instance (never from the AI)."""

    meeting_instance_id: UUID
    title: str
    start: datetime | None
    end: datetime | None
    organizer_email: str
    attendees: tuple[CalendarAttendee, ...] = ()
    sensitivity: Sensitivity = Sensitivity.STANDARD
    timezone: str = "America/Los_Angeles"


# --------------------------------------------------------------------------------------------
# Policy / permissions
# --------------------------------------------------------------------------------------------


class PolicyDecision(Frozen):
    allowed: bool
    reason: str
    code: str | None = None  # machine code, e.g. SkipReason value


class Recipient(Frozen):
    channel: DeliveryChannel
    address: str  # email address or Chat space resource name
    display_name: str | None = None


class RecipientDecision(Frozen):
    recipient: Recipient
    allowed: bool
    reason: str


# --------------------------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------------------------


class EmailMessage(Frozen):
    to: tuple[str, ...]
    subject: str
    html_body: str
    text_body: str
    idempotency_key: str  # added as a header; used for dedupe
    reply_to: str | None = None


class ChatMessage(Frozen):
    space: str  # "spaces/{id}"
    text: str
    cards_v2: tuple[dict[str, Any], ...] = ()
    request_id: str  # Chat API requestId => idempotent create
    thread_key: str | None = None


class DeliveryResult(Frozen):
    provider_message_id: str | None
    suppressed: bool = False
    detail: str | None = None


class AuditRecord(Frozen):
    action: AuditAction
    actor: str  # email, "system", or service identity
    meeting_instance_id: UUID | None = None
    target: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)  # MUST be redacted, no transcript text
    occurred_at: datetime | None = None


class MeetingInstanceView(Frozen):
    """API-facing read model of a meeting instance."""

    id: UUID
    title: str | None
    state: MeetingState
    organizer_email: str | None
    start: datetime | None
    end: datetime | None
    sensitivity: Sensitivity
    skip_reason: str | None = None
