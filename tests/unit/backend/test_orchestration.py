"""End-to-end orchestration over in-memory fakes: calendar → Meet events → transcript →
analysis → review → distribution, plus reschedule/cancel, duplicates, out-of-order events,
recurring-instance association, polling fallback and failure paths."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

from app.core.exceptions import (
    AIOutputValidationError,
    AIProviderError,
    ProviderNotAllowed,
    TranscriptAccessDenied,
)
from app.domain.enums import (
    AttendeeResponse,
    JobStatus,
    JobType,
    MeetingState,
    SummaryStatus,
    TranscriptPersistence,
    TranscriptSourceKind,
)
from app.domain.models import ConferenceRecord, ParsedMeetEvent, TranscriptRef, WorkspaceEvent
from app.meetings import service
from app.meetings.constants import CALENDAR_WATCH_KIND, MEET_EVENTS_KIND, calendar_watch_target
from tests.unit.backend.conftest import ATTENDEE, T0, Env, EnvFactory, make_event

S = MeetingState
SPACE = "spaces/SPACE1"


async def schedule(env: Env, *events: Any) -> None:
    env.calendar.events.extend(events)
    await env.enqueue(JobType.CALENDAR_SYNC, f"sync-{len(env.store.jobs)}")
    await env.drain()


def iid_of(env: Env, event_id: str = "evt1") -> UUID:
    return env.store.by_event(event_id)["id"]  # type: ignore[no-any-return]


def state(env: Env, event_id: str = "evt1") -> MeetingState:
    return MeetingState(env.store.by_event(event_id)["state"])


async def meet_event(env: Env, ce_id: str, kind: str, record: str, *,
                     transcript: str | None = None, space: str | None = SPACE,
                     record_start: Any = None) -> None:
    if record_start is not None:
        env.meet.records[record] = ConferenceRecord(name=record, space_name=space or SPACE,
                                                    start_time=record_start)
    parsed = ParsedMeetEvent(kind=kind, event_id=ce_id, space_name=space,
                             conference_record_name=record, transcript_name=transcript,
                             occurred_at=env.clock.now())
    await env.enqueue(JobType.HANDLE_MEET_EVENT, f"meet-event:{ce_id}",
                      payload={"parsed": parsed.model_dump(mode="json")})
    await env.drain()


async def started(env: Env, record: str = "conferenceRecords/C1", ce: str = "ce-start",
                  **kw: Any) -> None:
    kw.setdefault("record_start", T0 + timedelta(hours=2, minutes=2))
    await meet_event(env, ce, "CONFERENCE_STARTED", record, **kw)


async def transcript_ready(env: Env, record: str = "conferenceRecords/C1",
                           ce: str = "ce-tr", **kw: Any) -> None:
    await meet_event(env, ce, "TRANSCRIPT_FILE_GENERATED", record,
                     transcript=f"{record}/transcripts/T1", **kw)


# ---------------------------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------------------------


async def test_full_pipeline_with_manual_review(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    assert state(env) == S.SCHEDULED
    assert env.calendar.responses == [("evt1", AttendeeResponse.ACCEPTED)]
    assert env.store.instance(iid)["meet_space_name"] == SPACE
    assert env.events.created == [f"//meet.googleapis.com/{SPACE}"]
    assert env.store.subscriptions[(MEET_EVENTS_KIND, f"//meet.googleapis.com/{SPACE}")]
    # sync token persisted for the next incremental sync
    tgt = calendar_watch_target(env.settings.calendar_id)
    assert env.store.subscriptions[(CALENDAR_WATCH_KIND, tgt)].sync_token == "tok-1"

    env.clock.advance(hours=2)
    await started(env)
    assert state(env) == S.IN_PROGRESS
    assert env.store.instance(iid)["conference_record_name"] == "conferenceRecords/C1"

    env.clock.advance(hours=1, minutes=10)
    await transcript_ready(env)
    assert state(env) == S.PENDING_REVIEW  # default: manual approval
    summary = next(iter(env.store.summaries.values()))
    assert summary.status == SummaryStatus.PENDING_REVIEW
    ctx = env.analyzer.calls[0]
    assert ctx.organizer_email == "alex.rivera@orcarehab.com"  # trusted DB data
    assert {a.email for a in ctx.attendees} >= {ATTENDEE}
    # REFERENCE_ONLY: no transcript content stored
    assert env.store.contents == {}
    assert env.store.refs[iid].transcript_name == "conferenceRecords/C1/transcripts/T1"

    from app.domain.models import Principal

    org = Principal(email="alex.rivera@orcarehab.com")
    await service.approve_summary(env.container, org, iid)
    assert state(env) == S.DISTRIBUTING
    await env.drain()
    assert env.distributor.calls == [summary.id]
    assert state(env) == S.COMPLETED
    actions = env.store.audit_actions(iid)
    for a in ("INVITATION_RECEIVED", "INVITATION_ACCEPTED", "TRANSCRIPT_ACCESSED",
              "AI_ANALYSIS_STARTED", "AI_ANALYSIS_COMPLETED", "SUMMARY_APPROVED"):
        assert a in actions


async def test_auto_approval_distributes_and_temporary_persistence(
        env_factory: EnvFactory) -> None:
    env = env_factory(require_manual_approval=False,
                      transcript_persistence=TranscriptPersistence.TEMPORARY)
    await schedule(env, make_event())
    env.clock.advance(hours=3)
    await started(env)
    await transcript_ready(env)
    assert state(env) == S.COMPLETED
    _transcript, expires = env.store.contents[iid_of(env)]
    assert expires == env.clock.now() + timedelta(days=7)


async def test_read_only_mode_does_not_accept_and_stops_before_ai(
        env_factory: EnvFactory) -> None:
    env = env_factory(mode="READ_ONLY")
    await schedule(env, make_event())
    assert state(env) == S.SCHEDULED
    assert env.calendar.responses == []  # modify_calendar=False
    env.clock.advance(hours=3)
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.SKIPPED
    assert env.store.by_event("evt1")["skip_reason"] == "MODE_DISABLED"
    assert env.analyzer.calls == []
    assert len(env.transcripts.fetched) == 1  # access verified


async def test_bot_already_accepted_and_no_auto_accept(env_factory: EnvFactory) -> None:
    env = env_factory(auto_accept_invitations=False)
    await schedule(env, make_event("a", bot_response=AttendeeResponse.ACCEPTED),
                   make_event("b", bot_response=AttendeeResponse.NEEDS_ACTION))
    assert state(env, "a") == S.SCHEDULED
    assert state(env, "b") == S.SCHEDULED
    assert env.calendar.responses == []


# ---------------------------------------------------------------------------------------------
# Policy, reschedule, cancellation
# ---------------------------------------------------------------------------------------------


async def test_policy_denied_is_skipped_without_accepting(env: Env) -> None:
    await schedule(env, make_event(organizer="pat.doe@example.com"),
                   make_event("nomeet", code=None))
    assert state(env) == S.SKIPPED
    assert env.store.by_event("evt1")["skip_reason"] == "EXTERNAL_ORGANIZER"
    assert env.store.by_event("nomeet")["skip_reason"] == "NO_CONFERENCE"
    assert env.calendar.responses == []
    assert "INVITATION_REJECTED" in env.store.audit_actions(iid_of(env))


async def test_reschedule_updates_times_and_stays_scheduled(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    new_start = T0 + timedelta(days=1)
    await schedule(env, make_event(start=new_start, sequence=1,
                                   updated=T0 + timedelta(minutes=5),
                                   bot_response=AttendeeResponse.ACCEPTED))
    row = env.store.instance(iid)
    assert row["state"] == S.SCHEDULED
    assert row["start_time"] == new_start
    reasons = [r.details.get("reason") for r, _ in env.store.audit
               if r.meeting_instance_id == iid and r.action == "MEETING_STATE_CHANGED"]
    assert "rescheduled" in reasons
    assert len(env.calendar.responses) == 1  # not re-accepted


async def test_stale_update_is_ignored(env: Env) -> None:
    await schedule(env, make_event(sequence=2, updated=T0 + timedelta(minutes=10)))
    await schedule(env, make_event(sequence=1, updated=T0, start=T0 + timedelta(days=3)))
    assert env.store.by_event("evt1")["start_time"] == T0 + timedelta(hours=2)


async def test_cancel_then_restore(env: Env) -> None:
    await schedule(env, make_event())
    await schedule(env, make_event(status="cancelled", sequence=1, bot_response=None,
                                   updated=T0 + timedelta(minutes=1)))
    assert state(env) == S.CANCELLED
    await schedule(env, make_event(sequence=2, updated=T0 + timedelta(minutes=2),
                                   bot_response=AttendeeResponse.ACCEPTED))
    assert state(env) == S.SCHEDULED


async def test_bot_removed_from_attendees_cancels(env: Env) -> None:
    await schedule(env, make_event())
    await schedule(env, make_event(bot_response=None, sequence=1,
                                   updated=T0 + timedelta(minutes=1)))
    assert state(env) == S.CANCELLED


async def test_cancelled_unknown_event_creates_nothing(env: Env) -> None:
    await schedule(env, make_event(status="cancelled", bot_response=None))
    assert env.store.instances == {}


async def test_duplicate_process_invitation_jobs_are_idempotent(env: Env) -> None:
    ev = make_event()
    await schedule(env, ev)
    await schedule(env, ev)  # same idempotency key → no new job
    assert len(env.store.jobs_of(JobType.PROCESS_INVITATION)) == 1
    await env.enqueue(JobType.PROCESS_INVITATION, "manual-dup",
                      payload={"event": ev.model_dump(mode="json")})
    await env.drain()
    assert state(env) == S.SCHEDULED
    assert len(env.calendar.responses) == 1
    assert len(env.events.created) == 1


# ---------------------------------------------------------------------------------------------
# Meet events: duplicates, ordering, association
# ---------------------------------------------------------------------------------------------


async def test_duplicate_conference_started_is_idempotent(env: Env) -> None:
    await schedule(env, make_event())
    await started(env, ce="ce-1")
    await started(env, ce="ce-2")
    assert state(env) == S.IN_PROGRESS
    changes = [r for r, _ in env.store.audit if r.details.get("to") == "IN_PROGRESS"]
    assert len(changes) == 1


async def test_transcript_before_started_is_tolerated(env: Env) -> None:
    await schedule(env, make_event())
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.PENDING_REVIEW
    await started(env)  # late started event: no regression
    assert state(env) == S.PENDING_REVIEW
    await transcript_ready(env, ce="ce-tr-dup")  # duplicate transcript event
    assert len(env.analyzer.calls) == 1


async def test_events_for_cancelled_instance_are_ignored(env: Env) -> None:
    await schedule(env, make_event())
    await schedule(env, make_event(status="cancelled", bot_response=None, sequence=1,
                                   updated=T0 + timedelta(minutes=1)))
    await started(env)
    await transcript_ready(env)
    assert state(env) == S.CANCELLED
    assert env.store.by_event("evt1")["conference_record_name"] is None
    assert env.analyzer.calls == []


async def test_recurring_instances_associate_by_time_window(env: Env) -> None:
    week = timedelta(days=7)
    await schedule(env,
                   make_event("rec_20261214", recurring_event_id="rec"),
                   make_event("rec_20261221", recurring_event_id="rec",
                              start=T0 + timedelta(hours=2) + week))
    # second week's conference
    await started(env, record="conferenceRecords/W2",
                  record_start=T0 + week + timedelta(hours=2, minutes=1))
    assert state(env, "rec_20261214") == S.SCHEDULED
    assert state(env, "rec_20261221") == S.IN_PROGRESS
    # a transcript for a conference outside any window binds nothing
    await transcript_ready(env, record="conferenceRecords/X", ce="ce-x",
                           record_start=T0 + timedelta(days=3))
    assert state(env, "rec_20261214") == S.SCHEDULED


async def test_conference_bound_to_one_instance_only(env: Env) -> None:
    await schedule(env, make_event())
    await started(env)
    iid = iid_of(env)
    await started(env, record="conferenceRecords/C2", ce="ce-c2",
                  record_start=T0 + timedelta(hours=2, minutes=30))
    assert env.store.instance(iid)["conference_record_name"] == "conferenceRecords/C1"


async def test_flat_workspace_event_payload_from_webhook(env: Env) -> None:
    """A2's webhook enqueues the WorkspaceEvent itself; parsed with A2's parser."""
    await schedule(env, make_event())
    env.meet.records["conferenceRecords/C1"] = ConferenceRecord(
        name="conferenceRecords/C1", space_name=SPACE, start_time=T0 + timedelta(hours=2))
    ev = WorkspaceEvent(event_id="ce-flat",
                        event_type="google.workspace.meet.conference.v2.started",
                        subject=f"//meet.googleapis.com/{SPACE}", time=T0,
                        payload={"conferenceRecord": {"name": "conferenceRecords/C1"}})
    await env.enqueue(JobType.HANDLE_MEET_EVENT, "meet-event:ce-flat",
                      payload=ev.model_dump(mode="json"))
    await env.drain()
    assert state(env) == S.IN_PROGRESS


# ---------------------------------------------------------------------------------------------
# Reconcile + transcript polling fallback
# ---------------------------------------------------------------------------------------------


async def test_reconcile_moves_ended_meeting_and_polls_until_deadline(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.clock.advance(hours=3, minutes=1)  # after end
    stats = await service.reconcile(env.container)
    assert stats["instances_ended"] == 1
    assert state(env) == S.AWAITING_TRANSCRIPT
    await env.drain()  # first CHECK → none → re-scheduled
    checks = env.store.jobs_of(JobType.CHECK_TRANSCRIPT)
    assert len(checks) == 2
    assert env.store.instance(iid)["state"] == S.AWAITING_TRANSCRIPT
    env.clock.advance(hours=25)
    for _ in range(3):
        await env.drain()
    assert state(env) == S.SKIPPED
    assert env.store.instance(iid)["skip_reason"] == "NO_TRANSCRIPT"
    assert env.notifier.notices == [(iid, "NO_TRANSCRIPT")]


async def test_polling_finds_transcript(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.clock.advance(hours=4)
    env.transcripts.available[iid] = TranscriptRef(source=TranscriptSourceKind.DOCS_ATTACHMENT,
                                                   docs_document_id="doc-1")
    await service.reconcile(env.container)
    await env.drain()
    assert state(env) == S.PENDING_REVIEW
    assert env.store.jobs_of(JobType.ANALYZE_MEETING)[0].idempotency_key == \
        f"analyze:{iid}:doc-1"


async def test_transcript_access_denied_skips_with_notice(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.clock.advance(hours=4)
    env.transcripts.find_error = TranscriptAccessDenied("denied")
    await service.reconcile(env.container)
    await env.drain()
    assert state(env) == S.SKIPPED
    assert env.store.instance(iid)["skip_reason"] == "TRANSCRIPT_ACCESS_DENIED"
    assert env.notifier.notices == [(iid, "TRANSCRIPT_ACCESS_DENIED")]
    assert "TRANSCRIPT_ACCESS_DENIED" in env.store.audit_actions(iid)


async def test_fetch_access_denied_during_analysis(env: Env) -> None:
    await schedule(env, make_event())
    env.transcripts.fetch_error = TranscriptAccessDenied("denied")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.SKIPPED
    assert env.notifier.notices[-1][1] == "TRANSCRIPT_ACCESS_DENIED"


async def test_reconcile_redispatches_due_jobs_and_is_idempotent(env: Env) -> None:
    job = await env.enqueue(JobType.RETENTION_SWEEP, "lost-task")
    stats = await service.reconcile(env.container)
    assert stats["calendar_sync_enqueued"] == 1
    assert any(d.job_id == job.id and (d.dedupe_suffix or "").startswith("a0-rc")
               for d in env.dispatcher.dispatched)
    again = await service.reconcile(env.container)
    assert again["calendar_sync_enqueued"] == 0  # same minute → same key


# ---------------------------------------------------------------------------------------------
# Failures and retry
# ---------------------------------------------------------------------------------------------


async def test_ai_permanent_failure_marks_failed_and_notifies(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.analyzer.error = AIOutputValidationError("schema invalid after repairs")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.FAILED
    assert (iid, "PROCESSING_FAILED") in env.notifier.notices
    assert "AI_ANALYSIS_FAILED" in env.store.audit_actions(iid)

    # operator retry → re-analysis from the stored transcript reference
    from app.domain.enums import Role
    from app.domain.models import Principal

    env.analyzer.error = None
    await service.retry_meeting(env.container,
                                Principal(email="it.ops@orcarehab.com", roles=frozenset({Role.IT})),
                                iid)
    assert state(env) == S.TRANSCRIPT_READY
    await env.drain()
    assert state(env) == S.PENDING_REVIEW


async def test_ai_transient_failure_retries_with_backoff_then_fails(env: Env) -> None:
    await schedule(env, make_event())
    env.analyzer.error = AIProviderError("503")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    job = env.store.jobs_of(JobType.ANALYZE_MEETING)[0]
    assert job.status == JobStatus.RETRY_SCHEDULED
    assert state(env) == S.PROCESSING
    for _ in range(5):
        env.clock.advance(hours=2)
        await env.drain()
    assert job.status == JobStatus.FAILED
    assert job.attempts == 3
    assert state(env) == S.FAILED


async def test_distribution_pending_retries_then_completes(env_factory: EnvFactory) -> None:
    env = env_factory(require_manual_approval=False)
    env.distributor.result = False
    await schedule(env, make_event())
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.DISTRIBUTING
    env.distributor.result = True
    env.clock.advance(minutes=5)
    await env.drain()
    assert state(env) == S.COMPLETED


async def test_set_state_conflict_is_retried(env: Env) -> None:
    from app.core.exceptions import ConcurrencyConflict

    env.store.set_state_error = ConcurrencyConflict("race")
    await schedule(env, make_event())
    job = env.store.jobs_of(JobType.PROCESS_INVITATION)[0]
    assert job.status == JobStatus.RETRY_SCHEDULED
    env.store.set_state_error = None
    env.clock.advance(seconds=10)
    await env.drain()
    assert state(env) == S.SCHEDULED


# ---------------------------------------------------------------------------------------------
# Maintenance jobs
# ---------------------------------------------------------------------------------------------


async def test_renew_creates_calendar_watch_and_rotates_when_expiring(env: Env) -> None:
    env.calendar.watch_expiration = T0 + timedelta(days=6)
    await env.enqueue(JobType.RENEW_SUBSCRIPTIONS, "renew-1")
    await env.drain()
    assert len(env.calendar.watches) == 1
    channel_id, token, address, _ = env.calendar.watches[0]
    assert token == "synthetic-channel-token"
    assert address.endswith("/webhooks/calendar")
    env.clock.advance(days=5)  # within renew horizon
    await env.enqueue(JobType.RENEW_SUBSCRIPTIONS, "renew-2")
    await env.drain()
    assert len(env.calendar.watches) == 2
    assert env.calendar.stopped == [(channel_id, f"res-{channel_id}")]


async def test_renew_meet_subscription_for_active_space(env: Env) -> None:
    await schedule(env, make_event(start=T0 + timedelta(days=10)))
    env.clock.advance(days=6, hours=12)  # subscription expires at T0+7d
    await env.enqueue(JobType.RENEW_SUBSCRIPTIONS, "renew-m")
    await env.drain()
    assert env.events.renewed == ["subscriptions/1"]


async def test_renew_in_read_only_skips_calendar_watch(env_factory: EnvFactory) -> None:
    env = env_factory(mode="READ_ONLY")
    await env.enqueue(JobType.RENEW_SUBSCRIPTIONS, "renew-ro")
    await env.drain()
    assert env.calendar.watches == []


async def test_retention_sweep_calls_database_retention(env: Env, monkeypatch: Any) -> None:
    import app.database.retention as retention

    seen: list[Any] = []

    async def fake_run(uow: Any, now: Any, settings: Any) -> dict[str, int]:
        seen.append(now)
        return {"summaries_deleted": 0}

    monkeypatch.setattr(retention, "run_retention", fake_run)
    job_id, created = await service.enqueue_maintenance(env.container,
                                                        JobType.RETENTION_SWEEP)
    assert created
    await env.drain()
    assert seen == [T0]
    assert env.store.jobs[job_id].status == JobStatus.SUCCEEDED


async def test_provider_not_allowed_for_sensitive_meeting_is_policy_skip(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.analyzer.error = ProviderNotAllowed("provider not approved for HR data")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.SKIPPED
    assert env.store.instance(iid)["skip_reason"] == "POLICY_DENIED"
    assert (iid, "PROCESSING_FAILED") in env.notifier.notices
    assert "AI_ANALYSIS_FAILED" in env.store.audit_actions(iid)
    assert env.store.jobs_of(JobType.ANALYZE_MEETING)[0].status == JobStatus.SUCCEEDED


async def test_prompt_injection_warning_forces_review(env_factory: EnvFactory) -> None:
    env = env_factory(require_manual_approval=False)
    original = env.analyzer.analyze

    async def flagged(transcript: Any, context: Any) -> Any:
        result = await original(transcript, context)
        return result.model_copy(update={"warnings": ("PROMPT_INJECTION_SUSPECTED",)})

    env.analyzer.analyze = flagged  # type: ignore[method-assign]
    await schedule(env, make_event())
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.PENDING_REVIEW
    assert env.distributor.calls == []


async def test_hanging_analyzer_is_bounded_and_retried(env_factory: EnvFactory) -> None:
    import asyncio

    env = env_factory(ai_timeout_seconds=0.02, ai_max_retries=0)

    async def hang(transcript: Any, context: Any) -> Any:
        await asyncio.sleep(5)

    env.analyzer.analyze = hang  # type: ignore[method-assign]
    await schedule(env, make_event())
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    job = env.store.jobs_of(JobType.ANALYZE_MEETING)[0]
    assert job.status == JobStatus.RETRY_SCHEDULED
    assert (job.last_error or "").startswith("AI_TIMEOUT")


# ---------------------------------------------------------------------------------------------
# Phase D: unconfirmed deliveries (F7) and orphaned job failures (lease expiry)
# ---------------------------------------------------------------------------------------------


def _sending(env: Env, summary_id: UUID, iid: UUID, *, age: timedelta) -> None:
    import uuid as _uuid

    from app.database.models import NotificationDelivery
    from app.domain.enums import DeliveryChannel, DeliveryStatus

    env.store.deliveries.append(NotificationDelivery(
        id=_uuid.uuid4(), kind="SUMMARY", summary_id=summary_id, meeting_instance_id=iid,
        channel=DeliveryChannel.EMAIL, recipient="alex.rivera@orcarehab.com",
        status=DeliveryStatus.SENDING, idempotency_key="k", attempts=1,
        updated_at=env.clock.now() - age))


async def test_unconfirmed_gmail_send_stops_retrying_without_failure_notice(
        env_factory: EnvFactory) -> None:
    env = env_factory(require_manual_approval=False)
    env.distributor.result = False
    env.calendar.events.append(make_event())
    await env.enqueue(JobType.CALENDAR_SYNC, "s")
    await env.drain()
    iid = iid_of(env)
    # analysis → DISTRIBUTING; distribute keeps returning False
    env.transcripts.available[iid] = TranscriptRef(source=TranscriptSourceKind.MEET_API,
                                                   transcript_name="t")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    summary = next(iter(env.store.summaries.values()))
    job = env.store.jobs_of(JobType.DISTRIBUTE_SUMMARY)[0]
    # a fresh SENDING row (within lease) → still retrying
    _sending(env, summary.id, iid, age=timedelta(seconds=10))
    env.clock.advance(minutes=2)
    await env.drain()
    assert job.status == JobStatus.RETRY_SCHEDULED
    # once the SENDING row is older than the lease, stop: unconfirmed, no failure notice
    env.store.deliveries[0].updated_at = env.clock.now() - timedelta(hours=1)
    env.clock.advance(hours=1)
    await env.drain()
    assert job.status == JobStatus.SUCCEEDED
    row = env.store.instance(iid)
    assert row["state"] == S.DISTRIBUTING
    assert row["state_reason"] == "DELIVERY_UNCONFIRMED"
    assert env.notifier.notices == []
    assert "DELIVERY_FAILED" in env.store.audit_actions(iid)


async def test_reconcile_fails_instance_whose_last_job_died_with_lease(env: Env) -> None:
    await schedule(env, make_event())
    iid = iid_of(env)
    env.analyzer.error = AIProviderError("503")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    assert state(env) == S.PROCESSING
    job = env.store.jobs_of(JobType.ANALYZE_MEETING)[0]
    job.status = JobStatus.FAILED  # what claim() does when the last attempt's lease expires
    stats = await service.reconcile(env.container)
    assert stats["orphaned_failures"] == 1
    assert state(env) == S.FAILED
    assert env.notifier.notices == [(iid, "PROCESSING_FAILED")]
    again = await service.reconcile(env.container)
    assert again["orphaned_failures"] == 0
    assert len(env.notifier.notices) == 1


async def test_reconcile_leaves_instances_with_active_jobs_alone(env: Env) -> None:
    await schedule(env, make_event())
    env.analyzer.error = AIProviderError("503")
    await transcript_ready(env, record_start=T0 + timedelta(hours=2))
    stats = await service.reconcile(env.container)  # job is RETRY_SCHEDULED
    assert stats["orphaned_failures"] == 0
    assert state(env) == S.PROCESSING


async def test_rejected_invitation_is_stored_as_tombstone_only(env: Env) -> None:
    ev = make_event(organizer="pat.doe@example.com")
    await schedule(env, ev)
    row = env.store.by_event("evt1")
    assert row["state"] == S.SKIPPED
    assert row["skip_reason"] == "EXTERNAL_ORGANIZER"
    for col in ("title", "organizer_email", "start_time", "end_time", "meeting_code",
                "meet_uri", "meet_space_name"):
        assert row[col] is None, col
    assert env.store.participants[row["id"]] == []
    rejected = [r for r, _ in env.store.audit if r.action == "INVITATION_REJECTED"]
    assert rejected[0].details == {"code": "EXTERNAL_ORGANIZER", "organizer_domain": "example.com"}
    # re-sync of the same event version is not re-processed
    await schedule(env, ev)
    assert len(env.store.jobs_of(JobType.PROCESS_INVITATION)) == 1
    assert len([r for r, _ in env.store.audit if r.action == "INVITATION_REJECTED"]) == 1


async def test_previously_scheduled_meeting_denied_later_is_scrubbed(env: Env) -> None:
    await schedule(env, make_event())
    await schedule(env, make_event(code=None, sequence=1, updated=T0 + timedelta(minutes=1),
                                   bot_response=AttendeeResponse.ACCEPTED))
    row = env.store.by_event("evt1")
    assert row["state"] == S.SKIPPED
    assert row["skip_reason"] == "NO_CONFERENCE"
    assert row["title"] is None
