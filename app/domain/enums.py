"""Shared enumerations (SHARED CONTRACT — owned by lead orchestrator). Do not edit without lead."""

from __future__ import annotations

from enum import StrEnum


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class OperatingMode(StrEnum):
    MOCK = "MOCK"
    READ_ONLY = "READ_ONLY"
    PREVIEW = "PREVIEW"
    PILOT = "PILOT"
    PRODUCTION = "PRODUCTION"


class MeetingState(StrEnum):
    """Lifecycle state of a single meeting *instance* (see app/domain/lifecycle.py)."""

    DISCOVERED = "DISCOVERED"
    INVITED = "INVITED"
    ACCEPTED = "ACCEPTED"
    SCHEDULED = "SCHEDULED"
    IN_PROGRESS = "IN_PROGRESS"
    AWAITING_TRANSCRIPT = "AWAITING_TRANSCRIPT"
    TRANSCRIPT_READY = "TRANSCRIPT_READY"
    PROCESSING = "PROCESSING"
    PENDING_REVIEW = "PENDING_REVIEW"
    DISTRIBUTING = "DISTRIBUTING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class SkipReason(StrEnum):
    EXTERNAL_ORGANIZER = "EXTERNAL_ORGANIZER"
    NOT_IN_PILOT_ALLOWLIST = "NOT_IN_PILOT_ALLOWLIST"
    NO_CONFERENCE = "NO_CONFERENCE"  # event has no Google Meet link
    NO_TRANSCRIPT = "NO_TRANSCRIPT"  # transcript never became available
    TRANSCRIPT_ACCESS_DENIED = "TRANSCRIPT_ACCESS_DENIED"
    BOT_DECLINED = "BOT_DECLINED"
    POLICY_DENIED = "POLICY_DENIED"
    REAL_DATA_BLOCKED = "REAL_DATA_BLOCKED"  # dev guard: non-synthetic meeting outside prod
    MODE_DISABLED = "MODE_DISABLED"  # e.g. READ_ONLY stops before AI processing
    SUMMARY_REJECTED = "SUMMARY_REJECTED"  # reviewer rejected the summary


class JobType(StrEnum):
    CALENDAR_SYNC = "CALENDAR_SYNC"  # incremental calendar sync for the bot calendar
    PROCESS_INVITATION = "PROCESS_INVITATION"  # validate + accept + register one event instance
    ENSURE_MEET_SUBSCRIPTION = "ENSURE_MEET_SUBSCRIPTION"  # Workspace Events sub for a space
    HANDLE_MEET_EVENT = "HANDLE_MEET_EVENT"  # conference started / transcript fileGenerated
    CHECK_TRANSCRIPT = "CHECK_TRANSCRIPT"  # poll for transcript (fallback / delayed)
    ANALYZE_MEETING = "ANALYZE_MEETING"  # retrieve transcript + AI analysis
    DISTRIBUTE_SUMMARY = "DISTRIBUTE_SUMMARY"  # deliver approved summary (email + chat)
    RENEW_SUBSCRIPTIONS = "RENEW_SUBSCRIPTIONS"
    RETENTION_SWEEP = "RETENTION_SWEEP"


class JobStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    FAILED = "FAILED"  # permanently failed (attempts exhausted or non-retryable)
    CANCELLED = "CANCELLED"


class DeliveryChannel(StrEnum):
    EMAIL = "EMAIL"
    CHAT = "CHAT"


class DeliveryStatus(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"  # claimed; outcome unknown if process dies here
    SENT = "SENT"
    FAILED = "FAILED"  # retryable failure recorded
    SUPPRESSED = "SUPPRESSED"  # dry-run / preview / delivery disabled / policy
    ABANDONED = "ABANDONED"  # retries exhausted


class Role(StrEnum):
    """Existing ORCA organization roles."""

    EMPLOYEE = "EMPLOYEE"
    PROVIDER = "PROVIDER"
    SCRIBE = "SCRIBE"
    ADMIN = "ADMIN"
    IT = "IT"
    HR = "HR"


class Sensitivity(StrEnum):
    STANDARD = "STANDARD"
    CONFIDENTIAL = "CONFIDENTIAL"  # e.g. leadership, finance
    HR = "HR"
    CLINICAL = "CLINICAL"  # may contain PHI


class MeetingPermission(StrEnum):
    VIEW_SUMMARY = "VIEW_SUMMARY"
    APPROVE_SUMMARY = "APPROVE_SUMMARY"
    VIEW_TRANSCRIPT = "VIEW_TRANSCRIPT"
    MANAGE = "MANAGE"


class SummaryStatus(StrEnum):
    DRAFT = "DRAFT"
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class AIProviderName(StrEnum):
    MOCK = "mock"
    OPENAI = "openai"
    VERTEX_GEMINI = "vertex_gemini"
    ANTHROPIC = "anthropic"


class TranscriptPersistence(StrEnum):
    REFERENCE_ONLY = "REFERENCE_ONLY"  # store only Google resource references (default)
    TEMPORARY = "TEMPORARY"  # store text until transcript_retention_days, then purge
    PERSISTENT = "PERSISTENT"  # store text until summary retention (requires approval)


class TranscriptSourceKind(StrEnum):
    MEET_API = "MEET_API"  # conferenceRecords.transcripts.entries
    DOCS_ATTACHMENT = "DOCS_ATTACHMENT"  # Calendar event attachment -> Google Docs
    MOCK = "MOCK"


class Certainty(StrEnum):
    EXPLICIT = "EXPLICIT"  # stated verbatim in transcript
    INFERRED = "INFERRED"  # reasonably implied, flagged for review
    UNCERTAIN = "UNCERTAIN"


class AttendeeResponse(StrEnum):
    NEEDS_ACTION = "needsAction"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    TENTATIVE = "tentative"


class AuditAction(StrEnum):
    INVITATION_RECEIVED = "INVITATION_RECEIVED"
    INVITATION_ACCEPTED = "INVITATION_ACCEPTED"
    INVITATION_REJECTED = "INVITATION_REJECTED"
    MEETING_STATE_CHANGED = "MEETING_STATE_CHANGED"
    TRANSCRIPT_ACCESSED = "TRANSCRIPT_ACCESSED"
    TRANSCRIPT_ACCESS_DENIED = "TRANSCRIPT_ACCESS_DENIED"
    TRANSCRIPT_PURGED = "TRANSCRIPT_PURGED"
    AI_ANALYSIS_STARTED = "AI_ANALYSIS_STARTED"
    AI_ANALYSIS_COMPLETED = "AI_ANALYSIS_COMPLETED"
    AI_ANALYSIS_FAILED = "AI_ANALYSIS_FAILED"
    SUMMARY_VIEWED = "SUMMARY_VIEWED"
    SUMMARY_APPROVED = "SUMMARY_APPROVED"
    SUMMARY_REJECTED = "SUMMARY_REJECTED"
    DELIVERY_SENT = "DELIVERY_SENT"
    DELIVERY_FAILED = "DELIVERY_FAILED"
    DELIVERY_SUPPRESSED = "DELIVERY_SUPPRESSED"
    RECIPIENT_DENIED = "RECIPIENT_DENIED"
    ACCESS_DENIED = "ACCESS_DENIED"
    WEBHOOK_REJECTED = "WEBHOOK_REJECTED"
    DATA_DELETED = "DATA_DELETED"
    CONFIG_VIOLATION = "CONFIG_VIOLATION"
