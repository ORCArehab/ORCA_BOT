"""Meeting-orchestration constants and idempotency-key builders (ARCHITECTURE §6)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.domain.models import CalendarEvent

# workspace_subscriptions.kind values
CALENDAR_WATCH_KIND = "CALENDAR_WATCH"
MEET_EVENTS_KIND = "MEET_EVENTS"

MEET_CONFERENCE_STARTED = "google.workspace.meet.conference.v2.started"
MEET_TRANSCRIPT_GENERATED = "google.workspace.meet.transcript.v2.fileGenerated"
# Invitees can receive ONLY these two event types (ARCHITECTURE §2).
MEET_EVENT_TYPES: tuple[str, ...] = (MEET_CONFERENCE_STARTED, MEET_TRANSCRIPT_GENERATED)

# ParsedMeetEvent.kind values (produced by A2's parser)
KIND_CONFERENCE_STARTED = "CONFERENCE_STARTED"
KIND_CONFERENCE_ENDED = "CONFERENCE_ENDED"
KIND_TRANSCRIPT_FILE_GENERATED = "TRANSCRIPT_FILE_GENERATED"

# Conference ↔ instance association window (ARCHITECTURE §4)
WINDOW_BEFORE_START_MINUTES = 30
WINDOW_AFTER_END_MINUTES = 60
# Search radius passed to MeetingRepository.find_instances_for_space
SPACE_SEARCH_TOLERANCE_MINUTES = 24 * 60

# Renew watch channels / subscriptions expiring within this horizon.
RENEW_HORIZON_HOURS = 36

# Organizer notices (OrganizerNotifier)
NOTICE_NO_TRANSCRIPT = "NO_TRANSCRIPT"
NOTICE_ACCESS_DENIED = "TRANSCRIPT_ACCESS_DENIED"
NOTICE_PROCESSING_FAILED = "PROCESSING_FAILED"

SYSTEM_ACTOR = "system"


def meet_target(space_name: str) -> str:
    return f"//meet.googleapis.com/{space_name}"


def space_from_target(target: str) -> str | None:
    prefix = "//meet.googleapis.com/"
    return target[len(prefix):] if target.startswith(prefix) else None


def calendar_watch_target(calendar_id: str) -> str:
    return f"calendar:{calendar_id}"


def key_calendar_sync_push(channel_id: str, message_number: int) -> str:
    return f"calendar-sync:push:{channel_id}:{message_number}"


def key_calendar_sync_sched(now: datetime) -> str:
    return f"calendar-sync:sched:{now:%Y%m%d%H%M}"


def key_invitation(event: CalendarEvent) -> str:
    updated = event.updated.isoformat() if event.updated else "-"
    return f"invitation:{event.event_id}:{event.sequence}:{updated}"[:512]


def key_meet_sub(space_name: str) -> str:
    return f"meet-sub:{space_name}"


def key_meet_event(ce_id: str) -> str:
    return f"meet-event:{ce_id}"[:512]


def key_check_transcript(instance_id: UUID, bucket: int | str) -> str:
    return f"check-transcript:{instance_id}:{bucket}"


def key_analyze(instance_id: UUID, source_id: str, suffix: str | None = None) -> str:
    base = f"analyze:{instance_id}:{source_id}"
    return (f"{base}:{suffix}" if suffix else base)[:512]


def key_distribute(summary_id: UUID, suffix: str | None = None) -> str:
    base = f"distribute:{summary_id}"
    return f"{base}:{suffix}" if suffix else base


def key_hourly(job_type: str, now: datetime) -> str:
    return f"{job_type}:{now:%Y%m%d%H}"
