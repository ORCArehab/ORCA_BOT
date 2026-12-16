"""In-memory fakes for notification tests (UnitOfWork, policy, audit). Synthetic data only."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.database.models import MeetingInstance, MeetingSummary, NotificationDelivery
from app.domain.enums import (
    AttendeeResponse,
    AuditAction,
    DeliveryChannel,
    DeliveryStatus,
    Environment,
    MeetingPermission,
    OperatingMode,
    Sensitivity,
    SummaryStatus,
    TranscriptSourceKind,
)
from app.domain.models import (
    ActionItem,
    AuditRecord,
    CalendarAttendee,
    Decision,
    DiscussionTopic,
    MeetingAnalysis,
    MeetingContext,
    PolicyDecision,
    Principal,
    Recipient,
    RecipientDecision,
    TranscriptRef,
)

ORG = "orcarehab.com"
ORGANIZER = "alex.rivera@orcarehab.com"
ATTENDEE = "jordan.lee@orcarehab.com"
ATTENDEE2 = "sam.patel@orcarehab.com"
EXTERNAL = "partner@example.com"
BOT = "orcabot@orcarehab.com"
SPACE_OK = "spaces/AAAAokspace"
SPACE_DEPT = "spaces/AAAAdeptspace"
SPACE_NOT_ALLOWLISTED = "spaces/AAAAunknown"
DOCS_URL = "https://docs.google.com/document/d/synthetic-transcript-doc/edit"
START = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)  # 10:00 AM PST on Dec 16, 2026
END = datetime(2026, 12, 16, 18, 45, tzinfo=UTC)


def make_analysis(**overrides: Any) -> MeetingAnalysis:
    data: dict[str, Any] = {
        "meeting_title": "Weekly Clinic Ops Sync",
        "meeting_purpose": "Review scheduling backlog and staffing.",
        "executive_summary": "The team reviewed the scheduling backlog.\n\nStaffing is on track.",
        "discussion_topics": (DiscussionTopic(title="Scheduling backlog",
                                              summary="Backlog reduced by 20%."),),
        "decisions": (Decision(description="Move intake calls to mornings."),),
        "suggestions": ("Consider a second intake line.",),
        "action_items": (
            ActionItem(description="Draft the new intake schedule", assignee_name="Jordan Lee",
                       assignee_email=ATTENDEE, due_date_text="Friday",
                       assignment_certainty="EXPLICIT"),
            ActionItem(description="Email the vendor", assignee_email=EXTERNAL),
        ),
        "unresolved_questions": ("Who covers holidays?",),
        "follow_up_recommendations": ("Revisit staffing in January.",),
    }
    data.update(overrides)
    return MeetingAnalysis(**data)


def attendees(*extra: CalendarAttendee) -> tuple[CalendarAttendee, ...]:
    return (
        CalendarAttendee(email=ORGANIZER, display_name="Alex Rivera", organizer=True,
                         response_status=AttendeeResponse.ACCEPTED),
        CalendarAttendee(email=ATTENDEE, display_name="Jordan Lee",
                         response_status=AttendeeResponse.ACCEPTED),
        CalendarAttendee(email=EXTERNAL, display_name="Partner"),
        CalendarAttendee(email=BOT, is_self=True, response_status=AttendeeResponse.ACCEPTED),
        *extra,
    )


class FakeAudit:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def record(self, record: AuditRecord) -> None:
        self.records.append(record)

    def actions(self, action: AuditAction) -> list[AuditRecord]:
        return [r for r in self.records if r.action == action]


class FakePolicy:
    """Approximates the A6 contract: never external; email recipients must be internal (and
    meeting participants); Chat spaces must be in ``allowlisted_spaces``. ``deny`` forces a
    denial. ``transcript_viewers`` controls VIEW_TRANSCRIPT."""

    def __init__(self, *, allowlisted_spaces: Sequence[str] = (),
                 transcript_viewers: Sequence[str] = (ORGANIZER,)) -> None:
        self.allowlisted_spaces = set(allowlisted_spaces)
        self.transcript_viewers = set(transcript_viewers)
        self.deny: set[str] = set()
        self.calls: list[list[Recipient]] = []

    def is_internal(self, email: str) -> bool:
        return email.lower().endswith("@" + ORG)

    def classify_sensitivity(self, event: object) -> Sensitivity:
        return Sensitivity.STANDARD

    async def evaluate_invitation(self, event: object) -> PolicyDecision:
        return PolicyDecision(allowed=True, reason="ok")

    async def authorize_recipients(self, context: MeetingContext,
                                   candidates: Sequence[Recipient]
                                   ) -> Sequence[RecipientDecision]:
        self.calls.append(list(candidates))
        participants = {a.email.lower() for a in context.attendees} | {context.organizer_email}
        out = []
        for c in candidates:
            if c.address in self.deny:
                out.append(RecipientDecision(recipient=c, allowed=False, reason="forced"))
            elif c.channel == DeliveryChannel.CHAT:
                ok = c.address in self.allowlisted_spaces
                out.append(RecipientDecision(recipient=c, allowed=ok,
                                             reason="ok" if ok else "space not allowlisted"))
            else:
                ok = self.is_internal(c.address) and c.address in participants
                out.append(RecipientDecision(recipient=c, allowed=ok,
                                             reason="ok" if ok else "not authorized"))
        return out

    async def check_meeting_access(self, principal: Principal, instance: object,
                                   participants: object, permission: MeetingPermission
                                   ) -> PolicyDecision:
        if permission == MeetingPermission.VIEW_TRANSCRIPT:
            ok = principal.email.lower() in self.transcript_viewers
            return PolicyDecision(allowed=ok, reason="ok" if ok else "no transcript access")
        return PolicyDecision(allowed=True, reason="ok")


class FakeStore:
    def __init__(self, clock: FrozenClock) -> None:
        self.clock = clock
        self.instances: dict[UUID, MeetingInstance] = {}
        self.participants: dict[UUID, list[CalendarAttendee]] = {}
        self.summaries: dict[UUID, MeetingSummary] = {}
        self.refs: dict[UUID, TranscriptRef] = {}
        self.deliveries: dict[UUID, NotificationDelivery] = {}
        self.commits = 0


class _Meetings:
    def __init__(self, st: FakeStore) -> None:
        self.st = st

    async def get_instance(self, instance_id: UUID, *, for_update: bool = False
                           ) -> MeetingInstance | None:
        return self.st.instances.get(instance_id)

    async def list_participants(self, instance_id: UUID) -> Sequence[CalendarAttendee]:
        return list(self.st.participants.get(instance_id, []))


class _Summaries:
    def __init__(self, st: FakeStore) -> None:
        self.st = st

    async def get(self, summary_id: UUID) -> MeetingSummary | None:
        return self.st.summaries.get(summary_id)


class _Transcripts:
    def __init__(self, st: FakeStore) -> None:
        self.st = st

    async def get_ref(self, instance_id: UUID) -> TranscriptRef | None:
        return self.st.refs.get(instance_id)


class _Deliveries:
    def __init__(self, st: FakeStore) -> None:
        self.st = st

    async def get_or_create(self, summary_id: UUID | None, instance_id: UUID,
                            channel: DeliveryChannel, recipient: str, *, kind: str = "SUMMARY"
                            ) -> NotificationDelivery:
        key = hashlib.sha256(
            f"{instance_id}:{kind}:{summary_id or '-'}:{channel}:{recipient}".encode()
        ).hexdigest()
        for d in self.st.deliveries.values():
            if d.idempotency_key == key:
                return d
        d = NotificationDelivery(
            id=uuid.uuid4(), kind=kind, summary_id=summary_id, meeting_instance_id=instance_id,
            channel=channel, recipient=recipient, status=DeliveryStatus.PENDING,
            idempotency_key=key, attempts=0,
        )
        self.st.deliveries[d.id] = d
        return d

    async def claim_for_send(self, delivery_id: UUID) -> NotificationDelivery | None:
        d = self.st.deliveries[delivery_id]
        due = d.next_attempt_at is None or d.next_attempt_at <= self.st.clock.now()
        if d.status == DeliveryStatus.PENDING or (d.status == DeliveryStatus.FAILED and due):
            d.status = DeliveryStatus.SENDING
            d.attempts += 1
            return d
        return None

    async def mark_sent(self, delivery_id: UUID, provider_message_id: str | None) -> None:
        d = self.st.deliveries[delivery_id]
        d.status = DeliveryStatus.SENT
        d.provider_message_id = provider_message_id
        d.sent_at = self.st.clock.now()

    async def mark_failed(self, delivery_id: UUID, error: str, *,
                          next_attempt_at: datetime | None) -> None:
        d = self.st.deliveries[delivery_id]
        d.last_error = error
        d.next_attempt_at = next_attempt_at
        d.status = DeliveryStatus.FAILED if next_attempt_at else DeliveryStatus.ABANDONED

    async def mark_suppressed(self, delivery_id: UUID, reason: str) -> None:
        d = self.st.deliveries[delivery_id]
        d.status = DeliveryStatus.SUPPRESSED
        d.last_error = reason

    async def list_for_summary(self, summary_id: UUID) -> Sequence[NotificationDelivery]:
        return [d for d in self.st.deliveries.values() if d.summary_id == summary_id]


class FakeUoW:
    def __init__(self, st: FakeStore) -> None:
        self.st = st
        self.meetings = _Meetings(st)
        self.summaries = _Summaries(st)
        self.transcripts = _Transcripts(st)
        self.deliveries = _Deliveries(st)

    async def __aenter__(self) -> FakeUoW:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self.st.commits += 1

    async def rollback(self) -> None:
        return None


class FakeUoWFactory:
    def __init__(self, st: FakeStore) -> None:
        self.st = st

    def __call__(self) -> FakeUoW:
        return FakeUoW(self.st)


def seed_meeting(st: FakeStore, *, status: SummaryStatus = SummaryStatus.APPROVED,
                 analysis: MeetingAnalysis | None = None,
                 participants: Sequence[CalendarAttendee] | None = None,
                 sensitivity: Sensitivity = Sensitivity.STANDARD,
                 title: str = "Weekly Clinic Ops Sync",
                 transcript_url: str | None = DOCS_URL) -> tuple[UUID, UUID]:
    instance = MeetingInstance(
        id=uuid.uuid4(), meeting_id=uuid.uuid4(), calendar_event_id=f"evt-{uuid.uuid4().hex}",
        title=title, organizer_email=ORGANIZER, start_time=START, end_time=END,
        sensitivity=sensitivity, is_synthetic=True,
    )
    st.instances[instance.id] = instance
    st.participants[instance.id] = list(participants if participants is not None
                                        else attendees())
    summary = MeetingSummary(
        id=uuid.uuid4(), meeting_instance_id=instance.id, revision=1, status=status,
        analysis=(analysis or make_analysis()).model_dump(mode="json"), provider="mock",
        model="mock-deterministic-v1", prompt_version="v1", warnings=[],
    )
    st.summaries[summary.id] = summary
    if transcript_url:
        st.refs[instance.id] = TranscriptRef(source=TranscriptSourceKind.DOCS_ATTACHMENT,
                                             docs_document_id="synthetic-transcript-doc",
                                             export_uri=transcript_url)
    return instance.id, summary.id


def make_settings(**kw: Any) -> Settings:
    """Delivery-capable settings by default (PRODUCTION object only — nothing real is called;
    senders are in-memory mocks)."""
    base: dict[str, Any] = {
        "environment": Environment.PRODUCTION, "mode": OperatingMode.PRODUCTION,
        "production_enabled": True, "delivery_enabled": True, "dry_run": False,
        "require_manual_approval": True, "bot_email": BOT,
        "chat_space_allowlist": [SPACE_OK, SPACE_DEPT],
        "public_base_url": "https://orca-ai.internal.example.com",
        "job_backoff_base_seconds": 30, "job_backoff_max_seconds": 3600,
        "job_max_attempts": 3,
    }
    if kw.get("mode") not in (None, OperatingMode.PRODUCTION):
        base["environment"] = Environment.STAGING
        base["production_enabled"] = False
        base.setdefault("pilot_organizer_allowlist", [ORGANIZER])
    base.update(kw)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


Builder = Callable[..., Any]
