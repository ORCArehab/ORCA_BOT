"""SQLAlchemy 2 ORM models.

Initial schema CONTRACT written by the lead orchestrator; owned by Agent 3 (database) from
Phase B onward. Agent 3 may ADD columns, indexes and constraints, but must not rename or
remove columns used by other modules without lead approval.

All tables live in the dedicated schema ``settings.database_schema`` (default ``orca_ai``)
so the service can share an existing Cloud SQL instance with least-privilege credentials.
The ORM metadata always says ``orca_ai``; a different configured schema is applied at runtime
through ``schema_translate_map`` (see ``app/database/session.py`` and ``migrations/env.py``).

Async usage notes (important for every caller):

* Sessions are created with ``expire_on_commit=False`` so returned objects stay readable after
  ``uow.commit()``.
* ``created_at`` / ``updated_at`` use Python-side defaults (plus a server default for raw SQL)
  so their values are always loaded and never trigger implicit (sync) IO under asyncio.
* Relationships (``Meeting.instances``, ``MeetingInstance.meeting`` / ``participants``) are NOT
  eagerly loaded. Never touch them lazily in async code; use the repository methods
  (e.g. ``uow.meetings.list_participants``) instead.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.domain.enums import (
    AuditAction,
    Certainty,
    DeliveryChannel,
    DeliveryStatus,
    JobStatus,
    JobType,
    MeetingPermission,
    MeetingState,
    PhoneSessionStatus,
    Sensitivity,
    SummaryStatus,
    TranscriptSourceKind,
)

SCHEMA = "orca_ai"

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

JSONType = JSON().with_variant(JSONB(), "postgresql")

# Notification kinds (see DeliveryRepository.get_or_create docstring in app/domain/ports.py).
DELIVERY_KINDS: tuple[str, ...] = (
    "SUMMARY",
    "NO_TRANSCRIPT",
    "TRANSCRIPT_ACCESS_DENIED",
    "PROCESSING_FAILED",
)
# Workspace subscription kinds.
SUBSCRIPTION_KINDS: tuple[str, ...] = ("CALENDAR_WATCH", "MEET_EVENTS")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _enum(e: type) -> Enum:
    # VARCHAR + named CHECK constraint (ck_<table>_<enumname>) instead of a native PG enum:
    # adding a value later is a simple constraint swap instead of ALTER TYPE.
    return Enum(
        e,
        name=e.__name__.lower(),
        native_enum=False,
        length=40,
        validate_strings=True,
        create_constraint=True,
    )


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA, naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
        nullable=False,
    )


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


class Meeting(TimestampMixin, Base):
    """A calendar meeting series (or single event), keyed by iCalUID."""

    __tablename__ = "meetings"
    id: Mapped[uuid.UUID] = _uuid_pk()
    ical_uid: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    recurring_event_id: Mapped[str | None] = mapped_column(String(1024))
    title: Mapped[str | None] = mapped_column(String(1024))
    organizer_email: Mapped[str | None] = mapped_column(String(320), index=True)
    is_recurring: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sensitivity: Mapped[Sensitivity] = mapped_column(
        _enum(Sensitivity), default=Sensitivity.STANDARD, nullable=False
    )
    instances: Mapped[list[MeetingInstance]] = relationship(back_populates="meeting")


class MeetingInstance(TimestampMixin, Base):
    """One occurrence of a meeting — the unit of processing and of the lifecycle."""

    __tablename__ = "meeting_instances"
    __table_args__ = (
        CheckConstraint("version >= 1", name="version_positive"),
        # Reconciliation scans (list_in_states ... updated_before) on live rows only.
        Index(
            "ix_meeting_instances_state_updated_live",
            "state",
            "updated_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meetings.id", ondelete="CASCADE"), index=True, nullable=False
    )
    calendar_event_id: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    original_start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    title: Mapped[str | None] = mapped_column(String(1024))
    organizer_email: Mapped[str | None] = mapped_column(String(320), index=True)
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    calendar_sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    calendar_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    meet_space_name: Mapped[str | None] = mapped_column(String(255), index=True)
    meeting_code: Mapped[str | None] = mapped_column(String(64), index=True)
    meet_uri: Mapped[str | None] = mapped_column(String(512))
    # Set once the conference record for THIS instance is identified (time-window match).
    conference_record_name: Mapped[str | None] = mapped_column(String(255), unique=True)
    state: Mapped[MeetingState] = mapped_column(
        _enum(MeetingState), default=MeetingState.DISCOVERED, nullable=False, index=True
    )
    state_reason: Mapped[str | None] = mapped_column(String(255))
    skip_reason: Mapped[str | None] = mapped_column(String(64))
    sensitivity: Mapped[Sensitivity] = mapped_column(
        _enum(Sensitivity), default=Sensitivity.STANDARD, nullable=False
    )
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Optimistic concurrency: every state change does UPDATE ... WHERE version = :expected
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    transcript_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set by app.database.retention.delete_meeting_data (soft delete on request).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    meeting: Mapped[Meeting] = relationship(back_populates="instances")
    participants: Mapped[list[MeetingParticipant]] = relationship(
        back_populates="instance", cascade="all, delete-orphan", passive_deletes=True
    )
    __mapper_args__ = {"version_id_col": version}  # noqa: RUF012


class MeetingParticipant(TimestampMixin, Base):
    __tablename__ = "meeting_participants"
    __table_args__ = (UniqueConstraint("meeting_instance_id", "email"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    email: Mapped[str] = mapped_column(String(320), index=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255))
    response_status: Mapped[str | None] = mapped_column(String(32))
    is_organizer: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    instance: Mapped[MeetingInstance] = relationship(back_populates="participants")


class MeetingTranscript(TimestampMixin, Base):
    """Transcript REFERENCE (default). ``content`` only populated if persistence allows."""

    __tablename__ = "meeting_transcripts"
    __table_args__ = (
        UniqueConstraint("meeting_instance_id", "source"),
        CheckConstraint(
            "content IS NULL OR content_sha256 IS NOT NULL", name="content_has_sha256"
        ),
        # Retention sweep: only rows still holding content are candidates for purge.
        Index(
            "ix_meeting_transcripts_content_expiry",
            "content_expires_at",
            postgresql_where=text("content IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source: Mapped[TranscriptSourceKind] = mapped_column(
        _enum(TranscriptSourceKind), nullable=False
    )
    conference_record_name: Mapped[str | None] = mapped_column(String(255))
    transcript_name: Mapped[str | None] = mapped_column(String(512))
    docs_document_id: Mapped[str | None] = mapped_column(String(255))
    export_uri: Mapped[str | None] = mapped_column(String(1024))
    state: Mapped[str | None] = mapped_column(String(32))
    # Transcript (not meeting) start/end as reported by the source (TranscriptRef round trip).
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    segment_count: Mapped[int | None] = mapped_column(Integer)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    content: Mapped[str | None] = mapped_column(Text)  # NULL under REFERENCE_ONLY
    content_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MeetingSummary(TimestampMixin, Base):
    __tablename__ = "meeting_summaries"
    __table_args__ = (
        UniqueConstraint("meeting_instance_id", "revision"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[SummaryStatus] = mapped_column(
        _enum(SummaryStatus), default=SummaryStatus.DRAFT, nullable=False
    )
    analysis: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)  # MeetingAnalysis
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    estimated_cost_usd: Mapped[float] = mapped_column(Numeric(12, 6), default=0, nullable=False)
    transcript_sha256: Mapped[str | None] = mapped_column(String(64))
    warnings: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(320))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class MeetingDecision(TimestampMixin, Base):
    __tablename__ = "meeting_decisions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    summary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_summaries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    certainty: Mapped[Certainty] = mapped_column(_enum(Certainty), nullable=False)
    segment_refs: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)


class ActionItemRow(TimestampMixin, Base):
    __tablename__ = "action_items"
    id: Mapped[uuid.UUID] = _uuid_pk()
    summary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_summaries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    assignee_name: Mapped[str | None] = mapped_column(String(255))
    assignee_email: Mapped[str | None] = mapped_column(String(320), index=True)
    due_date: Mapped[date | None] = mapped_column(Date)
    assignment_certainty: Mapped[Certainty] = mapped_column(_enum(Certainty), nullable=False)
    segment_refs: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MeetingPermissionRow(TimestampMixin, Base):
    """Explicit per-meeting grants (beyond organizer/attendee defaults)."""

    __tablename__ = "meeting_permissions"
    __table_args__ = (UniqueConstraint("meeting_instance_id", "principal_email", "permission"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    principal_email: Mapped[str] = mapped_column(String(320), index=True, nullable=False)
    permission: Mapped[MeetingPermission] = mapped_column(
        _enum(MeetingPermission), nullable=False
    )
    granted_by: Mapped[str] = mapped_column(String(320), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationDelivery(TimestampMixin, Base):
    """One (instance, kind, summary, channel, recipient) delivery.
    ``idempotency_key`` UNIQUE => no duplicate sends."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        CheckConstraint(_in("kind", DELIVERY_KINDS), name="kind_valid"),
        CheckConstraint(
            "kind <> 'SUMMARY' OR summary_id IS NOT NULL", name="summary_kind_has_summary"
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        # Retry sweep: FAILED rows whose next attempt is due.
        Index(
            "ix_notification_deliveries_retry_due",
            "next_attempt_at",
            postgresql_where=text("status = 'FAILED'"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    # SUMMARY | NO_TRANSCRIPT | TRANSCRIPT_ACCESS_DENIED | PROCESSING_FAILED
    kind: Mapped[str] = mapped_column(String(32), default="SUMMARY", nullable=False)
    summary_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("meeting_summaries.id", ondelete="CASCADE"), index=True
    )
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True, nullable=False
    )
    channel: Mapped[DeliveryChannel] = mapped_column(_enum(DeliveryChannel), nullable=False)
    recipient: Mapped[str] = mapped_column(String(320), nullable=False)
    status: Mapped[DeliveryStatus] = mapped_column(
        _enum(DeliveryStatus), default=DeliveryStatus.PENDING, nullable=False, index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(255))
    last_error: Mapped[str | None] = mapped_column(String(1024))
    # Why the row is SUPPRESSED (dry-run, delivery disabled, policy, ...). Never message content.
    status_reason: Mapped[str | None] = mapped_column(String(255))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProcessingJob(TimestampMixin, Base):
    """Durable job record — source of truth. Cloud Tasks only *triggers* execution."""

    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        CheckConstraint(
            "status <> 'RUNNING' OR (locked_by IS NOT NULL AND locked_until IS NOT NULL)",
            name="running_has_lease",
        ),
        # Job polling (list_due / reconcile): due PENDING / RETRY_SCHEDULED rows by run_after.
        Index(
            "ix_processing_jobs_due",
            "run_after",
            postgresql_where=text("status IN ('PENDING', 'RETRY_SCHEDULED')"),
        ),
        # Lease-expiry scan: RUNNING rows by locked_until.
        Index(
            "ix_processing_jobs_lease",
            "locked_until",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        Index("ix_processing_jobs_status_run_after", "status", "run_after"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    job_type: Mapped[JobType] = mapped_column(_enum(JobType), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    meeting_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), index=True
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    # Indexed via ix_processing_jobs_status_run_after / ix_processing_jobs_due (no 1-col index).
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus), default=JobStatus.PENDING, nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=6, nullable=False)
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    locked_by: Mapped[str | None] = mapped_column(String(255))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(2048))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkspaceSubscription(TimestampMixin, Base):
    """Calendar watch channels and Workspace Events subscriptions (+ calendar sync token)."""

    __tablename__ = "workspace_subscriptions"
    __table_args__ = (
        UniqueConstraint("kind", "target_resource"),
        CheckConstraint(_in("kind", SUBSCRIPTION_KINDS), name="kind_valid"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # CALENDAR_WATCH | MEET_EVENTS
    target_resource: Mapped[str] = mapped_column(String(512), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(512), unique=True)
    resource_id: Mapped[str | None] = mapped_column(String(512))  # calendar resourceId
    sync_token: Mapped[str | None] = mapped_column(Text)
    last_message_number: Mapped[int | None] = mapped_column(BigInteger)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    meeting_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="SET NULL"), index=True
    )


class PhoneSession(TimestampMixin, Base):
    """The bot's phone call into one meeting instance (at most one per instance).

    Holds provider identifiers and storage URIs only: never the dial-in number, PIN, audio or
    transcript text. ``audio_uri`` is cleared once the audio object is deleted.
    """

    __tablename__ = "phone_sessions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    meeting_instance_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("meeting_instances.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    status: Mapped[PhoneSessionStatus] = mapped_column(
        _enum(PhoneSessionStatus), default=PhoneSessionStatus.PENDING, nullable=False,
        index=True,
    )
    call_sid: Mapped[str | None] = mapped_column(String(64), unique=True)
    recording_sid: Mapped[str | None] = mapped_column(String(64), unique=True)
    recording_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    audio_uri: Mapped[str | None] = mapped_column(String(1024))
    stt_operation: Mapped[str | None] = mapped_column(String(512))
    result_uri: Mapped[str | None] = mapped_column(String(1024))
    call_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    call_ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))


class AuditEvent(Base):
    """Append-only audit trail. Never stores transcript text or secrets."""

    __tablename__ = "audit_events"
    __table_args__ = (
        # Processing history for one instance, chronological.
        Index("ix_audit_events_instance_occurred", "meeting_instance_id", "occurred_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False,
        index=True,
    )
    action: Mapped[AuditAction] = mapped_column(_enum(AuditAction), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(320), nullable=False)
    # Intentionally no FK: audit outlives deleted meetings. Indexed by
    # ix_audit_events_instance_occurred (leading column).
    meeting_instance_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    target: Mapped[str | None] = mapped_column(String(512))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64))
