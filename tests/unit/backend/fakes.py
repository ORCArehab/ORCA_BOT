"""In-memory fakes for every port used by the backend (A1) unit tests.

The fake UnitOfWork simulates the parts of SQLAlchemy semantics the orchestration relies on:
* meeting instances are copied per unit of work; on commit a dirty instance is written back
  only if its version still matches (else ``StaleDataError``, like ``version_id_col``);
* ``conference_record_name`` uniqueness → ``IntegrityError`` at commit;
* writes to other repositories are staged and applied at commit (rollback discards them).
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import ConcurrencyConflict, WebhookVerificationError
from app.database.models import (
    MeetingInstance,
    MeetingSummary,
    NotificationDelivery,
    ProcessingJob,
    WorkspaceSubscription,
)
from app.domain.enums import (
    AttendeeResponse,
    DeliveryChannel,
    JobStatus,
    JobType,
    MeetingPermission,
    MeetingState,
    Role,
    Sensitivity,
    SkipReason,
)
from app.domain.models import (
    AnalysisResult,
    AuditRecord,
    CalendarAttendee,
    CalendarEvent,
    CalendarSyncResult,
    ConferenceRecord,
    MeetingAnalysis,
    MeetingContext,
    PolicyDecision,
    Principal,
    SubscriptionInfo,
    TokenUsage,
    Transcript,
    TranscriptRef,
    TranscriptSegment,
    WatchChannel,
)


class _UniqueViolation(Exception):
    sqlstate = "23505"


_INSTANCE_COLS = [a.key for a in MeetingInstance.__mapper__.column_attrs]


def _snapshot(inst: MeetingInstance) -> dict[str, Any]:
    return {k: getattr(inst, k) for k in _INSTANCE_COLS}


# =============================================================================================
# Store + UnitOfWork
# =============================================================================================


@dataclass
class FakeStore:
    clock: Any
    instances: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    participants: dict[UUID, list[CalendarAttendee]] = field(default_factory=dict)
    permissions: dict[tuple[UUID, str], frozenset[MeetingPermission]] = field(
        default_factory=dict)
    jobs: dict[UUID, ProcessingJob] = field(default_factory=dict)
    refs: dict[UUID, TranscriptRef] = field(default_factory=dict)
    contents: dict[UUID, tuple[Transcript, datetime | None]] = field(default_factory=dict)
    summaries: dict[UUID, MeetingSummary] = field(default_factory=dict)
    deliveries: list[NotificationDelivery] = field(default_factory=list)
    subscriptions: dict[tuple[str, str], WorkspaceSubscription] = field(default_factory=dict)
    audit: list[tuple[AuditRecord, str | None]] = field(default_factory=list)
    commits: int = 0
    # test hook: raise from set_state (e.g. ConcurrencyConflict)
    set_state_error: Exception | None = None
    lease_extensions_fail: bool = False

    # helpers for assertions
    def instance(self, iid: UUID) -> dict[str, Any]:
        return self.instances[iid]

    def by_event(self, event_id: str) -> dict[str, Any]:
        for row in self.instances.values():
            if row["calendar_event_id"] == event_id:
                return row
        raise KeyError(event_id)

    def jobs_of(self, job_type: JobType) -> list[ProcessingJob]:
        return [j for j in self.jobs.values() if j.job_type == job_type]

    def audit_actions(self, iid: UUID | None = None) -> list[str]:
        return [str(r.action) for r, _ in self.audit
                if iid is None or r.meeting_instance_id == iid]


class FakeUoW:
    def __init__(self, store: FakeStore) -> None:
        self.store = store
        self.loaded: dict[UUID, tuple[MeetingInstance, dict[str, Any]]] = {}
        self.new: dict[UUID, MeetingInstance] = {}
        self.staged: list[Callable[[], None]] = []
        self.committed = False
        self.meetings = FakeMeetingRepo(self)
        self.jobs = FakeJobRepo(self)
        self.transcripts = FakeTranscriptRepo(self)
        self.summaries = FakeSummaryRepo(self)
        self.deliveries = FakeDeliveryRepo(self)
        self.subscriptions = FakeSubscriptionRepo(self)
        self.audit = FakeAuditRepo(self)

    async def __aenter__(self) -> FakeUoW:
        return self

    async def __aexit__(self, *exc: object) -> None:
        if not self.committed:
            await self.rollback()

    async def commit(self) -> None:
        s = self.store
        # optimistic locking
        writes: list[tuple[UUID, dict[str, Any]]] = []
        for iid, (inst, original) in self.loaded.items():
            current = _snapshot(inst)
            if current == original:
                continue
            stored = s.instances.get(iid)
            if stored is None or stored["version"] != original["version"]:
                raise StaleDataError("version mismatch")
            current["version"] = original["version"] + 1
            current["updated_at"] = s.clock.now()
            writes.append((iid, current))
        for iid, inst in self.new.items():
            row = _snapshot(inst)
            row["updated_at"] = row.get("updated_at") or s.clock.now()
            writes.append((iid, row))
        # uniqueness of conference_record_name
        final = {k: dict(v) for k, v in s.instances.items()}
        for iid, row in writes:
            final[iid] = row
        names = [r["conference_record_name"] for r in final.values()
                 if r["conference_record_name"]]
        if len(names) != len(set(names)):
            raise IntegrityError("UPDATE meeting_instances", {}, _UniqueViolation("unique"))
        for iid, row in writes:
            s.instances[iid] = row
        for op in self.staged:
            op()
        self.staged.clear()
        self.committed = True
        s.commits += 1
        # refresh originals so a second commit in the same UoW works
        for iid, (inst, _) in list(self.loaded.items()):
            inst.version = s.instances[iid]["version"]
            self.loaded[iid] = (inst, _snapshot(inst))
        for iid, inst in self.new.items():
            self.loaded[iid] = (inst, _snapshot(inst))
        self.new.clear()
        self.committed = False  # allow further work; __aexit__ rolls back only staged

    async def rollback(self) -> None:
        self.staged.clear()
        self.new.clear()
        self.loaded.clear()

    # -- identity map ----------------------------------------------------------------------
    def track(self, iid: UUID) -> MeetingInstance | None:
        if iid in self.loaded:
            return self.loaded[iid][0]
        if iid in self.new:
            return self.new[iid]
        row = self.store.instances.get(iid)
        if row is None:
            return None
        inst = MeetingInstance(**{k: v for k, v in row.items() if k in _INSTANCE_COLS})
        self.loaded[iid] = (inst, _snapshot(inst))
        return inst


class FakeUoWFactory:
    def __init__(self, store: FakeStore) -> None:
        self.store = store

    def __call__(self) -> FakeUoW:
        return FakeUoW(self.store)


class FakeMeetingRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def upsert_from_event(self, event: CalendarEvent, *, sensitivity: Sensitivity,
                                internal_domains: set[str], bot_email: str
                                ) -> tuple[MeetingInstance, bool]:
        s = self.uow.store
        existing = await self.get_instance_by_event_id(event.event_id)
        fields_ = {
            "title": event.summary, "organizer_email": event.organizer_email,
            "start_time": event.start, "end_time": event.end,
            "calendar_sequence": event.sequence, "calendar_updated_at": event.updated,
            "meeting_code": event.meeting_code, "meet_uri": event.meet_uri,
            "original_start_time": event.original_start_time, "sensitivity": sensitivity,
            "is_synthetic": event.is_synthetic,
        }
        if existing is not None:
            for k, v in fields_.items():
                setattr(existing, k, v)
            inst, created = existing, False
        else:
            inst = MeetingInstance(
                id=uuid.uuid4(), meeting_id=uuid.uuid4(), calendar_event_id=event.event_id,
                state=MeetingState.DISCOVERED, version=1, meet_space_name=event.meet_space_name,
                conference_record_name=None, state_reason=None, skip_reason=None,
                transcript_deadline_at=None, deleted_at=None, created_at=s.clock.now(),
                updated_at=s.clock.now(), **fields_,
            )
            self.uow.new[inst.id] = inst
            created = True
        iid = inst.id
        people = [a for a in event.attendees if not a.is_self]
        self.uow.staged.append(lambda: s.participants.__setitem__(iid, people))
        return inst, created

    async def get_instance(self, instance_id: UUID, *, for_update: bool = False
                           ) -> MeetingInstance | None:
        return self.uow.track(instance_id)

    async def get_instance_by_event_id(self, calendar_event_id: str) -> MeetingInstance | None:
        for inst in self.uow.new.values():
            if inst.calendar_event_id == calendar_event_id:
                return inst
        for iid, row in self.uow.store.instances.items():
            if row["calendar_event_id"] == calendar_event_id:
                return self.uow.track(iid)
        return None

    async def find_instances_for_space(self, space_name: str, *, around: datetime,
                                       tolerance_minutes: int = 120
                                       ) -> Sequence[MeetingInstance]:
        tol = timedelta(minutes=tolerance_minutes)
        out = []
        for iid, row in self.uow.store.instances.items():
            if row["meet_space_name"] != space_name or row["start_time"] is None:
                continue
            if row["start_time"] - tol <= around <= (row["end_time"] or row["start_time"]) + tol:
                inst = self.uow.track(iid)
                assert inst is not None
                out.append(inst)
        return out

    async def set_state(self, instance: MeetingInstance, state: MeetingState, *,
                        reason: str | None = None, skip_reason: str | None = None) -> None:
        if self.uow.store.set_state_error is not None:
            raise self.uow.store.set_state_error
        instance.state = state
        instance.state_reason = reason
        if skip_reason is not None or state != MeetingState.SKIPPED:
            instance.skip_reason = skip_reason

    async def bind_conference_record(self, instance: MeetingInstance,
                                     conference_record_name: str) -> bool:
        if instance.conference_record_name == conference_record_name:
            return True
        for iid, row in self.uow.store.instances.items():
            if iid != instance.id and row["conference_record_name"] == conference_record_name:
                return False
        instance.conference_record_name = conference_record_name
        return True

    async def list_in_states(self, states: Sequence[MeetingState], *,
                             updated_before: datetime | None = None,
                             limit: int = 100) -> Sequence[MeetingInstance]:
        out = []
        for iid, row in self.uow.store.instances.items():
            if row["state"] not in states:
                continue
            if updated_before is not None and row["updated_at"] >= updated_before:
                continue
            inst = self.uow.track(iid)
            assert inst is not None
            out.append(inst)
        return out[:limit]

    async def list_participants(self, instance_id: UUID) -> Sequence[CalendarAttendee]:
        return list(self.uow.store.participants.get(instance_id, []))

    async def list_explicit_permissions(self, instance_id: UUID, email: str
                                        ) -> frozenset[MeetingPermission]:
        return self.uow.store.permissions.get((instance_id, email), frozenset())


class FakeJobRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def enqueue(self, job_type: JobType, idempotency_key: str, *,
                      meeting_instance_id: UUID | None = None,
                      payload: dict[str, Any] | None = None,
                      run_after: datetime | None = None,
                      max_attempts: int | None = None) -> tuple[ProcessingJob, bool]:
        s = self.uow.store
        for j in s.jobs.values():
            if j.idempotency_key == idempotency_key:
                return j, False
        job = ProcessingJob(
            id=uuid.uuid4(), job_type=job_type, idempotency_key=idempotency_key,
            meeting_instance_id=meeting_instance_id, payload=copy.deepcopy(payload or {}),
            status=JobStatus.PENDING, attempts=0, max_attempts=max_attempts or 3,
            run_after=run_after or s.clock.now(), locked_by=None, locked_until=None,
            last_error=None, completed_at=None, created_at=s.clock.now(),
            updated_at=s.clock.now(),
        )
        self.uow.staged.append(lambda: s.jobs.__setitem__(job.id, job))
        return job, True

    def _claimable(self, j: ProcessingJob, now: datetime) -> bool:
        if j.status in (JobStatus.PENDING, JobStatus.RETRY_SCHEDULED):
            return bool(j.run_after <= now)
        return j.status == JobStatus.RUNNING and j.locked_until is not None \
            and j.locked_until < now

    async def claim(self, job_id: UUID, worker_id: str, lease_seconds: int
                    ) -> ProcessingJob | None:
        s = self.uow.store
        now = s.clock.now()
        j = s.jobs.get(job_id)
        if j is None or not self._claimable(j, now):
            return None
        j.status = JobStatus.RUNNING
        j.attempts += 1
        j.locked_by = worker_id
        j.locked_until = now + timedelta(seconds=lease_seconds)
        return j

    async def complete(self, job_id: UUID, worker_id: str) -> None:
        j = self.uow.store.jobs[job_id]
        if j.locked_by != worker_id:
            raise ConcurrencyConflict("lease lost")
        if j.locked_by == worker_id:
            j.status = JobStatus.SUCCEEDED
            j.completed_at = self.uow.store.clock.now()
            j.locked_by = j.locked_until = None

    async def fail(self, job_id: UUID, worker_id: str, error: str, *,
                   retry_at: datetime | None) -> None:
        j = self.uow.store.jobs[job_id]
        if j.locked_by != worker_id:
            raise ConcurrencyConflict("lease lost")
        j.last_error = error
        j.locked_by = j.locked_until = None
        if retry_at is None:
            j.status = JobStatus.FAILED
        else:
            j.status = JobStatus.RETRY_SCHEDULED
            j.run_after = retry_at

    async def extend_lease(self, job_id: UUID, worker_id: str, lease_seconds: int) -> bool:
        s = self.uow.store
        if s.lease_extensions_fail:
            return False
        j = s.jobs.get(job_id)
        if j is None or j.locked_by != worker_id or j.status != JobStatus.RUNNING:
            return False
        j.locked_until = s.clock.now() + timedelta(seconds=lease_seconds)
        return True

    async def list_due(self, *, limit: int = 100) -> Sequence[ProcessingJob]:
        now = self.uow.store.clock.now()
        due = [j for j in self.uow.store.jobs.values() if self._claimable(j, now)]
        due.sort(key=lambda j: (j.run_after, j.created_at))
        return due[:limit]

    async def get(self, job_id: UUID) -> ProcessingJob | None:
        return self.uow.store.jobs.get(job_id)

    async def list_for_instance(self, instance_id: UUID) -> Sequence[ProcessingJob]:
        jobs = [j for j in self.uow.store.jobs.values()
                if j.meeting_instance_id == instance_id]
        return sorted(jobs, key=lambda j: j.created_at)


class FakeTranscriptRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def upsert_ref(self, instance_id: UUID, ref: TranscriptRef) -> None:
        self.uow.staged.append(lambda: self.uow.store.refs.__setitem__(instance_id, ref))

    async def get_ref(self, instance_id: UUID) -> TranscriptRef | None:
        return self.uow.store.refs.get(instance_id)

    async def store_content(self, instance_id: UUID, transcript: Transcript, *,
                            expires_at: datetime | None) -> None:
        self.uow.staged.append(
            lambda: self.uow.store.contents.__setitem__(instance_id, (transcript, expires_at)))

    async def load_content(self, instance_id: UUID) -> Transcript | None:
        item = self.uow.store.contents.get(instance_id)
        return item[0] if item else None

    async def purge_expired(self, now: datetime) -> int:
        return 0


class FakeSummaryRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def create(self, instance_id: UUID, result: AnalysisResult, *,
                     transcript_sha256: str | None, expires_at: datetime | None,
                     status: str) -> MeetingSummary:
        s = self.uow.store
        revision = 1 + sum(1 for x in s.summaries.values()
                           if x.meeting_instance_id == instance_id)
        summary = MeetingSummary(
            id=uuid.uuid4(), meeting_instance_id=instance_id, revision=revision, status=status,
            analysis=result.analysis.model_dump(mode="json"), provider=result.provider,
            model=result.model, prompt_version=result.prompt_version,
            input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens,
            estimated_cost_usd=0, transcript_sha256=transcript_sha256,
            warnings=list(result.warnings), reviewed_by=None, reviewed_at=None,
            expires_at=expires_at, created_at=s.clock.now(), updated_at=s.clock.now(),
        )
        self.uow.staged.append(lambda: s.summaries.__setitem__(summary.id, summary))
        return summary

    async def get(self, summary_id: UUID) -> MeetingSummary | None:
        return self.uow.store.summaries.get(summary_id)

    async def get_latest(self, instance_id: UUID) -> MeetingSummary | None:
        items = [x for x in self.uow.store.summaries.values()
                 if x.meeting_instance_id == instance_id]
        return max(items, key=lambda x: x.revision) if items else None

    async def set_status(self, summary_id: UUID, status: str, *,
                         reviewed_by: str | None = None) -> None:
        s = self.uow.store

        def op() -> None:
            x = s.summaries[summary_id]
            x.status = status
            x.reviewed_by = reviewed_by
            x.reviewed_at = s.clock.now()
        self.uow.staged.append(op)


class FakeDeliveryRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def list_for_summary(self, summary_id: UUID) -> Sequence[NotificationDelivery]:
        return [d for d in self.uow.store.deliveries if d.summary_id == summary_id]

    async def get_or_create(self, *a: Any, **k: Any) -> NotificationDelivery:
        raise NotImplementedError

    async def claim_for_send(self, delivery_id: UUID) -> NotificationDelivery | None:
        raise NotImplementedError

    async def mark_sent(self, delivery_id: UUID, provider_message_id: str | None) -> None:
        raise NotImplementedError

    async def mark_failed(self, delivery_id: UUID, error: str, *,
                          next_attempt_at: datetime | None) -> None:
        raise NotImplementedError

    async def mark_suppressed(self, delivery_id: UUID, reason: str) -> None:
        raise NotImplementedError


class FakeSubscriptionRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def upsert(self, kind: str, target_resource: str, *, external_id: str | None,
                     resource_id: str | None = None, expires_at: datetime | None = None,
                     meeting_instance_id: UUID | None = None) -> WorkspaceSubscription:
        s = self.uow.store
        sub = s.subscriptions.get((kind, target_resource))
        if sub is None:
            sub = WorkspaceSubscription(id=uuid.uuid4(), kind=kind,
                                        target_resource=target_resource, sync_token=None,
                                        last_message_number=None, active=True)
        sub_ref = sub

        def op() -> None:
            sub_ref.external_id = external_id
            sub_ref.resource_id = resource_id
            sub_ref.expires_at = expires_at
            sub_ref.active = True
            if meeting_instance_id is not None:
                sub_ref.meeting_instance_id = meeting_instance_id
            s.subscriptions[(kind, target_resource)] = sub_ref
        self.uow.staged.append(op)
        return sub

    async def get(self, kind: str, target_resource: str) -> WorkspaceSubscription | None:
        return self.uow.store.subscriptions.get((kind, target_resource))

    async def get_by_external_id(self, external_id: str) -> WorkspaceSubscription | None:
        for sub in self.uow.store.subscriptions.values():
            if sub.external_id == external_id:
                return sub
        return None

    async def list_expiring(self, before: datetime) -> Sequence[WorkspaceSubscription]:
        return [x for x in self.uow.store.subscriptions.values()
                if x.active and x.expires_at is not None and x.expires_at < before]

    async def save_sync_token(self, kind: str, target_resource: str, token: str | None) -> None:
        s = self.uow.store

        def op() -> None:
            sub = s.subscriptions.get((kind, target_resource))
            if sub is None:
                sub = WorkspaceSubscription(id=uuid.uuid4(), kind=kind,
                                            target_resource=target_resource, external_id=None,
                                            active=False, expires_at=None, resource_id=None)
                s.subscriptions[(kind, target_resource)] = sub
            sub.sync_token = token
        self.uow.staged.append(op)

    async def record_message_number(self, external_id: str, number: int) -> bool:
        return True


class FakeAuditRepo:
    def __init__(self, uow: FakeUoW) -> None:
        self.uow = uow

    async def append(self, record: AuditRecord, *, request_id: str | None = None) -> None:
        self.uow.staged.append(lambda: self.uow.store.audit.append((record, request_id)))


# =============================================================================================
# Service fakes
# =============================================================================================


class FakeCalendar:
    def __init__(self) -> None:
        self.events: list[CalendarEvent] = []
        self.sync_tokens_seen: list[str | None] = []
        self.responses: list[tuple[str, AttendeeResponse]] = []
        self.watches: list[tuple[str, str, str, int]] = []
        self.stopped: list[tuple[str, str]] = []
        self.watch_expiration: datetime | None = None

    async def sync(self, sync_token: str | None) -> CalendarSyncResult:
        self.sync_tokens_seen.append(sync_token)
        events, self.events = tuple(self.events), []
        return CalendarSyncResult(events=events,
                                  next_sync_token=f"tok-{len(self.sync_tokens_seen)}")

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        return None

    async def respond(self, event_id: str, response: AttendeeResponse) -> None:
        self.responses.append((event_id, response))

    async def watch(self, channel_id: str, token: str, address: str, ttl_seconds: int
                    ) -> WatchChannel:
        self.watches.append((channel_id, token, address, ttl_seconds))
        return WatchChannel(channel_id=channel_id, resource_id=f"res-{channel_id}",
                            expiration=self.watch_expiration)

    async def stop_channel(self, channel_id: str, resource_id: str) -> None:
        self.stopped.append((channel_id, resource_id))


class FakeMeet:
    def __init__(self) -> None:
        self.spaces: dict[str, str] = {}
        self.records: dict[str, ConferenceRecord] = {}

    async def resolve_space(self, meeting_code: str) -> str | None:
        return self.spaces.get(meeting_code)

    async def list_conference_records(self, space_name: str, *,
                                      start_after: datetime | None = None,
                                      start_before: datetime | None = None
                                      ) -> Sequence[ConferenceRecord]:
        return [r for r in self.records.values() if r.space_name == space_name]

    async def get_conference_record(self, name: str) -> ConferenceRecord | None:
        return self.records.get(name)

    async def list_transcripts(self, conference_record_name: str) -> Sequence[TranscriptRef]:
        return []

    async def list_transcript_entries(self, transcript_name: str
                                      ) -> Sequence[TranscriptSegment]:
        return []


class FakeWorkspaceEvents:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.created: list[str] = []
        self.renewed: list[str] = []
        self.missing: set[str] = set()

    async def create_subscription(self, target_resource: str, event_types: Sequence[str],
                                  pubsub_topic: str) -> SubscriptionInfo:
        self.created.append(target_resource)
        return SubscriptionInfo(name=f"subscriptions/{len(self.created)}",
                                target_resource=target_resource, event_types=tuple(event_types),
                                expire_time=self.clock.now() + timedelta(days=7))

    async def renew_subscription(self, name: str) -> SubscriptionInfo:
        from app.core.exceptions import NotFoundError

        if name in self.missing:
            raise NotFoundError("gone")
        self.renewed.append(name)
        return SubscriptionInfo(name=name, target_resource="", event_types=(),
                                expire_time=self.clock.now() + timedelta(days=7))

    async def delete_subscription(self, name: str) -> None:
        return None


SEGMENTS = (
    TranscriptSegment(ref="T0001", speaker="Alex Rivera", text="Let's ship the pilot Friday."),
    TranscriptSegment(ref="T0002", speaker="Sam Lee", text="Agreed, I'll prepare the checklist."),
)


class FakeTranscripts:
    def __init__(self) -> None:
        self.available: dict[UUID, TranscriptRef] = {}
        self.find_error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.fetched: list[TranscriptRef] = []

    async def find_transcript(self, instance: MeetingInstance) -> TranscriptRef | None:
        if self.find_error is not None:
            raise self.find_error
        return self.available.get(instance.id)

    async def fetch(self, ref: TranscriptRef, *,
                    instance: MeetingInstance | None = None) -> Transcript:
        if self.fetch_error is not None:
            raise self.fetch_error
        self.fetched.append(ref)
        return Transcript(ref=ref, segments=SEGMENTS)


class FakeAnalyzer:
    def __init__(self) -> None:
        self.calls: list[MeetingContext] = []
        self.error: Exception | None = None

    async def analyze(self, transcript: Transcript, context: MeetingContext) -> AnalysisResult:
        self.calls.append(context)
        if self.error is not None:
            raise self.error
        return AnalysisResult(
            analysis=MeetingAnalysis(meeting_title=context.title,
                                     executive_summary="Synthetic summary."),
            provider="mock", model="mock-deterministic-v1", prompt_version="test-v1",
            usage=TokenUsage(input_tokens=10, output_tokens=5),
        )


class FakeDistributor:
    def __init__(self) -> None:
        self.calls: list[UUID] = []
        self.result = True

    async def distribute(self, summary_id: UUID) -> bool:
        self.calls.append(summary_id)
        return self.result


class FakeNotifier:
    def __init__(self) -> None:
        self.notices: list[tuple[UUID, str]] = []

    async def notify_organizer(self, instance_id: UUID, notice: str) -> None:
        self.notices.append((instance_id, notice))


class FakePolicy:
    """Internal organizer + Meet link required; organizer/attendees can view; organizer and
    ADMIN can approve."""

    def __init__(self, domain: str = "orcarehab.com") -> None:
        self.domain = domain

    def is_internal(self, email: str) -> bool:
        return email.lower().endswith("@" + self.domain)

    def classify_sensitivity(self, event: CalendarEvent) -> Sensitivity:
        return Sensitivity.STANDARD

    async def evaluate_invitation(self, event: CalendarEvent) -> PolicyDecision:
        if not event.organizer_email or not self.is_internal(event.organizer_email):
            return PolicyDecision(allowed=False, reason="external organizer",
                                  code=SkipReason.EXTERNAL_ORGANIZER)
        if not event.meeting_code:
            return PolicyDecision(allowed=False, reason="no meet", code=SkipReason.NO_CONFERENCE)
        return PolicyDecision(allowed=True, reason="ok")

    async def authorize_recipients(self, context: Any, candidates: Any) -> Any:
        return []

    async def check_meeting_access(self, principal: Principal, instance: MeetingInstance,
                                   participants: Sequence[CalendarAttendee],
                                   permission: MeetingPermission) -> PolicyDecision:
        email = principal.email.lower()
        is_org = (instance.organizer_email or "").lower() == email
        admin = Role.ADMIN in principal.roles
        if permission == MeetingPermission.VIEW_SUMMARY:
            ok = is_org or admin or any(p.email.lower() == email for p in participants)
        elif permission == MeetingPermission.MANAGE:
            ok = is_org or admin or Role.IT in principal.roles  # IT: status/retry only
        else:
            ok = is_org or admin
        return PolicyDecision(allowed=ok, reason="ok" if ok else "denied")


class FakeAuditLogger:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def record(self, record: AuditRecord) -> None:
        self.records.append(record)


class FakeVerifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, tuple[str, ...]]] = []

    async def verify_google_oidc(self, authorization_header: str | None, *,
                                 allowed_service_accounts: Sequence[str]) -> str:
        self.calls.append((authorization_header, tuple(allowed_service_accounts)))
        if authorization_header != "Bearer good":
            raise WebhookVerificationError("bad token")
        return "caller@orca-ai-local.iam.gserviceaccount.com"

    async def verify_calendar_channel_token(self, token: str | None) -> None:
        return None

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        return None


class FakeSecrets:
    async def get_secret(self, name: str) -> str:
        return "synthetic-channel-token"

    async def set_secret(self, name: str, value: str) -> None:
        return None


class PassthroughRedactor:
    def redact(self, value: Any) -> Any:
        return value


class Dummy:
    """Placeholder for ports a test does not exercise."""


__all__ = ["ConcurrencyConflict", "DeliveryChannel"]
