"""JobType → handler registry (every JobType must be registered; see unit tests)."""

from __future__ import annotations

from collections.abc import Mapping

from app.domain.enums import JobType
from app.meetings.calendar_handlers import handle_calendar_sync, handle_process_invitation
from app.meetings.maintenance_handlers import (
    distribute_failed,
    handle_distribute_summary,
    handle_renew_subscriptions,
    handle_retention_sweep,
)
from app.meetings.meet_handlers import handle_ensure_meet_subscription, handle_meet_event
from app.meetings.transcript_handlers import (
    analyze_failed,
    check_transcript_failed,
    handle_analyze_meeting,
    handle_check_transcript,
)
from app.workers.jobs import JobHandler


def default_registry() -> Mapping[JobType, JobHandler]:
    return {
        JobType.CALENDAR_SYNC: JobHandler(handle_calendar_sync),
        JobType.PROCESS_INVITATION: JobHandler(handle_process_invitation),
        JobType.ENSURE_MEET_SUBSCRIPTION: JobHandler(handle_ensure_meet_subscription),
        JobType.HANDLE_MEET_EVENT: JobHandler(handle_meet_event),
        JobType.CHECK_TRANSCRIPT: JobHandler(handle_check_transcript, check_transcript_failed),
        JobType.ANALYZE_MEETING: JobHandler(handle_analyze_meeting, analyze_failed),
        JobType.DISTRIBUTE_SUMMARY: JobHandler(handle_distribute_summary, distribute_failed),
        JobType.RENEW_SUBSCRIPTIONS: JobHandler(handle_renew_subscriptions),
        JobType.RETENTION_SWEEP: JobHandler(handle_retention_sweep),
    }
