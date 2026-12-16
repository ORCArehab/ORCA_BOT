"""Programmable in-memory Google Workspace fake (MOCK mode + tests). No network, ever.

One ``MockWorkspace`` implements ``GoogleCredentialsProvider``, ``CalendarClient``,
``MeetClient``, ``DocsClient`` and ``WorkspaceEventsClient`` over shared state, so a scenario
can be scripted end to end::

    ws = MockWorkspace(clock=clock)
    ev = ws.add_event(summary="Weekly sync", start=t0)          # bot invited, synthetic
    rec = ws.start_conference(ev.event_id)                      # + conference.started event
    ws.end_conference(rec.name)
    ws.publish_transcript(rec.name, [("Alex Rivera", "Hello")]) # + fileGenerated event
    ws.published_events  # -> WorkspaceEvent objects to feed the Meet event handler

Failure injection: ``deny_access("meet")``, ``expire_credentials()``,
``inject_rate_limit("meet.list_transcripts", times=2)``, ``invalidate_sync_tokens()``.
All data is synthetic (``@orcarehab.com`` employees, ``@example.com`` externals).
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.core.exceptions import CredentialsExpired, RateLimited
from app.domain.enums import AttendeeResponse, TranscriptSourceKind
from app.domain.models import (
    CalendarAttendee,
    CalendarEvent,
    CalendarSyncResult,
    ConferenceRecord,
    EventAttachment,
    SubscriptionInfo,
    TranscriptRef,
    TranscriptSegment,
    WatchChannel,
    WorkspaceEvent,
)
from app.domain.ports import Clock
from app.integrations.google_common.errors import (
    GoogleNotFound,
    GooglePermissionDenied,
)
from app.integrations.google_meet.events import (
    EVENT_TYPE_CONFERENCE_STARTED,
    EVENT_TYPE_TRANSCRIPT_FILE_GENERATED,
)
from app.integrations.google_meet.workspace_events import MEET_EVENT_TYPES
from app.integrations.transcripts import DOCS_MIME

SERVICES = frozenset({"calendar", "meet", "docs", "events", "auth"})
DEFAULT_ORGANIZER = "alex.rivera@orcarehab.com"
DEFAULT_ATTENDEES = ("jamie.chen@orcarehab.com",)
_TOPIC = "projects/orca-ai-local/topics/orca-ai-workspace-events"


def _short_hash(*parts: object, n: int = 10) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:n]


def _meeting_code(seed: str) -> str:
    h = hashlib.sha256(seed.encode()).digest()
    letters = "".join(chr(ord("a") + b % 26) for b in h[:10])
    return f"{letters[:3]}-{letters[3:7]}-{letters[7:10]}"


def _event_id_suffix(start: datetime) -> str:
    return start.strftime("%Y%m%dT%H%M%SZ")


@dataclass
class _RateLimit:
    remaining: int
    retry_after: float


@dataclass
class MockWorkspace:
    clock: Clock
    bot_email: str = "orcabot@orcarehab.com"
    pubsub_topic: str = _TOPIC

    events: dict[str, CalendarEvent] = field(default_factory=dict)
    spaces: dict[str, str] = field(default_factory=dict)  # meeting code -> spaces/{id}
    conference_records: dict[str, ConferenceRecord] = field(default_factory=dict)
    transcripts: dict[str, list[TranscriptRef]] = field(default_factory=dict)
    entries: dict[str, tuple[TranscriptSegment, ...]] = field(default_factory=dict)
    documents: dict[str, tuple[TranscriptSegment, ...]] = field(default_factory=dict)
    subscriptions: dict[str, SubscriptionInfo] = field(default_factory=dict)
    channels: dict[str, WatchChannel] = field(default_factory=dict)
    responses: list[tuple[str, AttendeeResponse]] = field(default_factory=list)
    published_events: list[WorkspaceEvent] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)

    _changes: list[tuple[int, str]] = field(default_factory=list)
    _version: int = 0
    _sync_epoch: int = 0
    _denied: set[str] = field(default_factory=set)
    _denied_resources: set[str] = field(default_factory=set)
    _credentials_expired: bool = False
    _rate_limits: dict[str, _RateLimit] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    # ================================================================ failure injection
    def deny_access(self, *services: str, resource: str | None = None) -> None:
        """Deny a whole service ("calendar"|"meet"|"docs"|"events") or one resource name."""
        for s in services:
            if s not in SERVICES:
                raise ValueError(f"unknown service {s}")
            self._denied.add(s)
        if resource:
            self._denied_resources.add(resource)

    def allow_access(self, *services: str, resource: str | None = None) -> None:
        for s in services:
            self._denied.discard(s)
        if resource:
            self._denied_resources.discard(resource)

    def expire_credentials(self, expired: bool = True) -> None:
        self._credentials_expired = expired

    def inject_rate_limit(self, operation: str, *, times: int = 1, retry_after: float = 1.0
                          ) -> None:
        """Next ``times`` calls of ``operation`` (e.g. "meet.list_transcripts") raise
        ``RateLimited``."""
        self._rate_limits[operation] = _RateLimit(times, retry_after)

    def invalidate_sync_tokens(self) -> None:
        """Simulate Calendar 410 GONE: every previously issued sync token becomes invalid."""
        self._sync_epoch += 1

    def _enter(self, op: str, resource: str | None = None) -> None:
        self.calls.append(op)
        if self._credentials_expired:
            raise CredentialsExpired("Mock bot credentials expired")
        service = op.split(".", 1)[0]
        if service in self._denied or (resource is not None and resource in self._denied_resources):
            raise GooglePermissionDenied(f"Mock permission denied ({op})")
        rl = self._rate_limits.get(op)
        if rl is not None and rl.remaining > 0:
            rl.remaining -= 1
            raise RateLimited(f"Mock rate limit ({op})", retry_after_seconds=rl.retry_after)

    # ================================================================ credentials
    async def get_access_token(self) -> str:
        self._enter("auth.get_access_token")
        return "mock-access-token"

    def invalidate(self) -> None:
        return None

    # ================================================================ scenario helpers
    def _record_change(self, event: CalendarEvent) -> CalendarEvent:
        self._version += 1
        self.events[event.event_id] = event
        self._changes.append((self._version, event.event_id))
        return event

    def space_for_code(self, meeting_code: str) -> str:
        if meeting_code not in self.spaces:
            self.spaces[meeting_code] = f"spaces/mock{_short_hash(meeting_code, n=12)}"
        return self.spaces[meeting_code]

    def add_event(
        self,
        *,
        summary: str = "Synthetic team sync",
        start: datetime | None = None,
        duration: timedelta = timedelta(minutes=30),
        organizer: str = DEFAULT_ORGANIZER,
        attendees: Iterable[str] = DEFAULT_ATTENDEES,
        invite_bot: bool = True,
        bot_response: AttendeeResponse = AttendeeResponse.NEEDS_ACTION,
        with_meet: bool = True,
        meeting_code: str | None = None,
        synthetic: bool = True,
        event_id: str | None = None,
        ical_uid: str | None = None,
        recurring_event_id: str | None = None,
        original_start_time: datetime | None = None,
        status: str = "confirmed",
    ) -> CalendarEvent:
        start = start or (self.clock.now() + timedelta(hours=1))
        n = next(self._ids)
        event_id = event_id or f"mockevt{n:05d}{_short_hash(summary, start, n=6)}"
        people: list[CalendarAttendee] = [CalendarAttendee(
            email=organizer.lower(), organizer=True,
            response_status=AttendeeResponse.ACCEPTED)]
        people += [CalendarAttendee(email=a.lower()) for a in attendees
                   if a.lower() != organizer.lower()]
        if invite_bot:
            people.append(CalendarAttendee(email=self.bot_email, is_self=True,
                                           display_name="ORCA AI",
                                           response_status=bot_response))
        code = (meeting_code or _meeting_code(recurring_event_id or event_id)) if with_meet \
            else None
        event = CalendarEvent(
            event_id=event_id,
            ical_uid=ical_uid or f"{recurring_event_id or event_id}@google.com",
            recurring_event_id=recurring_event_id,
            original_start_time=original_start_time,
            status=status,
            summary=summary,
            organizer_email=organizer.lower(),
            creator_email=organizer.lower(),
            start=start,
            end=start + duration,
            attendees=tuple(people),
            meet_space_name=None,
            meeting_code=code,
            meet_uri=f"https://meet.google.com/{code}" if code else None,
            conference_id=code,
            updated=self.clock.now(),
            sequence=0,
            is_synthetic=synthetic,
        )
        if code:
            self.space_for_code(code)
        return self._record_change(event)

    def add_recurring_event(
        self,
        *,
        first_start: datetime,
        count: int = 3,
        interval: timedelta = timedelta(days=7),
        series_id: str | None = None,
        **kwargs: Any,
    ) -> list[CalendarEvent]:
        """Expanded instances (like ``singleEvents=true``) sharing ONE Meet space."""
        series_id = series_id or f"mockseries{next(self._ids):05d}"
        code = kwargs.pop("meeting_code", None) or _meeting_code(series_id)
        out = []
        for i in range(count):
            st = first_start + i * interval
            out.append(self.add_event(
                start=st, event_id=f"{series_id}_{_event_id_suffix(st)}",
                recurring_event_id=series_id, original_start_time=st,
                ical_uid=f"{series_id}@google.com", meeting_code=code, **kwargs))
        return out

    def update_event(self, event_id: str, **changes: Any) -> CalendarEvent:
        current = self.events[event_id]
        data = current.model_dump()
        data.update(changes)
        if "start" in changes and "end" not in changes and current.start and current.end:
            data["end"] = changes["start"] + (current.end - current.start)
        data["sequence"] = current.sequence + 1
        data["updated"] = self.clock.now()
        return self._record_change(CalendarEvent.model_validate(data))

    def cancel_event(self, event_id: str) -> CalendarEvent:
        return self.update_event(event_id, status="cancelled")

    def start_conference(self, event_id: str, *, start_time: datetime | None = None,
                         emit_event: bool = True) -> ConferenceRecord:
        event = self.events[event_id]
        if not event.meeting_code:
            raise ValueError("event has no Meet conference")
        space = self.space_for_code(event.meeting_code)
        start_time = start_time or self.clock.now()
        name = f"conferenceRecords/mockconf{next(self._ids):05d}"
        rec = ConferenceRecord(name=name, space_name=space, start_time=start_time)
        self.conference_records[name] = rec
        if emit_event:
            self.emit(EVENT_TYPE_CONFERENCE_STARTED, space,
                      {"conferenceRecord": {"name": name}}, time=start_time)
        return rec

    def end_conference(self, name: str, *, end_time: datetime | None = None
                       ) -> ConferenceRecord:
        rec = self.conference_records[name]
        rec = rec.model_copy(update={"end_time": end_time or self.clock.now()})
        self.conference_records[name] = rec
        return rec

    def publish_transcript(
        self,
        conference_record_name: str,
        segments: Sequence[tuple[str | None, str]] | Sequence[TranscriptSegment],
        *,
        state: str = "FILE_GENERATED",
        attach_to_event: str | None = None,
        in_meet: bool = True,
        emit_event: bool = True,
    ) -> TranscriptRef:
        """Publish a transcript for a conference (Meet entries + a Docs copy).

        ``attach_to_event`` also adds the Doc as an attachment on that calendar event
        instance (the Calendar fallback path).
        """
        rec = self.conference_records[conference_record_name]
        segs = self._segments(segments, rec.start_time)
        tid = f"mocktr{next(self._ids):05d}"
        tname = f"{conference_record_name}/transcripts/{tid}"
        doc_id = f"mockdoc{_short_hash(tname, n=20)}"
        ref = TranscriptRef(
            source=TranscriptSourceKind.MOCK,
            conference_record_name=conference_record_name,
            transcript_name=tname,
            docs_document_id=doc_id,
            export_uri=f"https://docs.google.com/document/d/{doc_id}/edit",
            state=state,
            start_time=rec.start_time,
            end_time=rec.end_time,
        )
        if in_meet:
            self.transcripts.setdefault(conference_record_name, []).append(ref)
            self.entries[tname] = segs
        self.documents[doc_id] = segs
        if attach_to_event:
            ev = self.events[attach_to_event]
            att = EventAttachment(file_id=doc_id, title=f"{ev.summary} - Transcript",
                                  mime_type=DOCS_MIME, file_url=ref.export_uri)
            self.update_event(attach_to_event, attachments=(*ev.attachments, att))
        if emit_event and in_meet and state == "FILE_GENERATED":
            self.emit(EVENT_TYPE_TRANSCRIPT_FILE_GENERATED, rec.space_name,
                      {"transcript": {"name": tname}})
        return ref

    @staticmethod
    def _segments(segments: Sequence[tuple[str | None, str]] | Sequence[TranscriptSegment],
                  base: datetime) -> tuple[TranscriptSegment, ...]:
        out: list[TranscriptSegment] = []
        items: Sequence[object] = segments
        for i, s in enumerate(items, start=1):
            if isinstance(s, TranscriptSegment):
                out.append(s.model_copy(update={"ref": f"T{i:04d}"}))
            else:
                if not (isinstance(s, tuple) and len(s) == 2):
                    raise TypeError("segments must be (speaker, text) tuples")
                speaker: str | None = s[0]
                text: str = s[1]
                st = base + timedelta(seconds=15 * (i - 1))
                out.append(TranscriptSegment(ref=f"T{i:04d}", speaker=speaker, text=text,
                                             start_time=st, end_time=st + timedelta(seconds=14)))
        return tuple(out)

    def emit(self, event_type: str, space_name: str, payload: dict[str, Any], *,
             time: datetime | None = None) -> WorkspaceEvent:
        """Record a Workspace Events CloudEvent (as Pub/Sub would deliver it)."""
        sub = next((s for s in self.subscriptions.values()
                    if s.target_resource == f"//meet.googleapis.com/{space_name}"), None)
        ev = WorkspaceEvent(
            event_id=f"mockce{next(self._ids):06d}",
            event_type=event_type,
            subject=f"//meet.googleapis.com/{space_name}",
            time=time or self.clock.now(),
            source=f"//workspaceevents.googleapis.com/{sub.name}" if sub else None,
            payload=payload,
            pubsub_message_id=f"mockmsg{next(self._ids):06d}",
        )
        self.published_events.append(ev)
        return ev

    def pubsub_envelope(self, event: WorkspaceEvent) -> dict[str, Any]:
        """Pub/Sub push JSON body for ``event`` (for webhook tests / local simulation)."""
        import base64
        import json

        attrs = {
            "ce-id": event.event_id, "ce-type": event.event_type,
            "ce-specversion": "1.0", "ce-datacontenttype": "application/json",
        }
        if event.subject:
            attrs["ce-subject"] = event.subject
        if event.source:
            attrs["ce-source"] = event.source
        if event.time:
            attrs["ce-time"] = event.time.isoformat().replace("+00:00", "Z")
        return {
            "message": {
                "attributes": attrs,
                "data": base64.b64encode(json.dumps(event.payload).encode()).decode(),
                "messageId": event.pubsub_message_id or event.event_id,
                "publishTime": (event.time or self.clock.now()).isoformat(),
            },
            "subscription": "projects/orca-ai-local/subscriptions/orca-ai-workspace-events-push",
        }

    # ================================================================ CalendarClient
    async def sync(self, sync_token: str | None) -> CalendarSyncResult:
        self._enter("calendar.sync")
        since: int | None = None
        if sync_token:
            parts = sync_token.removeprefix("mock-sync-").split("-")
            if len(parts) == 2 and parts[0] == str(self._sync_epoch) and parts[1].isdigit():
                since = int(parts[1])
        token = f"mock-sync-{self._sync_epoch}-{self._version}"
        if since is None:
            events = tuple(e for e in self.events.values() if e.status != "cancelled")
            return CalendarSyncResult(events=events, next_sync_token=token,
                                      full_sync_performed=True)
        changed_ids = list(dict.fromkeys(eid for v, eid in self._changes if v > since))
        return CalendarSyncResult(events=tuple(self.events[i] for i in changed_ids),
                                  next_sync_token=token)

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        self._enter("calendar.get_event", event_id)
        return self.events.get(event_id)

    async def respond(self, event_id: str, response: AttendeeResponse) -> None:
        self._enter("calendar.respond", event_id)
        ev = self.events.get(event_id)
        if ev is None:
            raise GoogleNotFound("Mock calendar event not found")
        if not any(a.is_self for a in ev.attendees):
            raise GoogleNotFound("Bot is not an attendee")
        attendees = tuple(a.model_copy(update={"response_status": response}) if a.is_self else a
                          for a in ev.attendees)
        self.responses.append((event_id, response))
        self._version += 1
        self.events[event_id] = ev.model_copy(update={"attendees": attendees,
                                                      "updated": self.clock.now()})
        self._changes.append((self._version, event_id))

    async def watch(self, channel_id: str, token: str, address: str, ttl_seconds: int
                    ) -> WatchChannel:
        self._enter("calendar.watch")
        ch = WatchChannel(channel_id=channel_id,
                          resource_id=f"mockres{_short_hash(channel_id)}",
                          expiration=self.clock.now() + timedelta(seconds=ttl_seconds))
        self.channels[channel_id] = ch
        return ch

    async def stop_channel(self, channel_id: str, resource_id: str) -> None:
        self._enter("calendar.stop_channel")
        self.channels.pop(channel_id, None)

    # ================================================================ MeetClient
    async def resolve_space(self, meeting_code: str) -> str | None:
        self._enter("meet.resolve_space")
        if meeting_code.startswith("spaces/"):
            return meeting_code
        return self.spaces.get(meeting_code.lower())

    async def list_conference_records(
        self, space_name: str, *, start_after: datetime | None = None,
        start_before: datetime | None = None,
    ) -> Sequence[ConferenceRecord]:
        self._enter("meet.list_conference_records", space_name)
        recs = [r for r in self.conference_records.values() if r.space_name == space_name
                and (start_after is None or r.start_time >= start_after)
                and (start_before is None or r.start_time <= start_before)]
        return sorted(recs, key=lambda r: r.start_time, reverse=True)

    async def get_conference_record(self, name: str) -> ConferenceRecord | None:
        self._enter("meet.get_conference_record", name)
        return self.conference_records.get(name)

    async def list_transcripts(self, conference_record_name: str) -> Sequence[TranscriptRef]:
        self._enter("meet.list_transcripts", conference_record_name)
        return list(self.transcripts.get(conference_record_name, []))

    async def list_transcript_entries(self, transcript_name: str
                                      ) -> Sequence[TranscriptSegment]:
        self._enter("meet.list_transcript_entries", transcript_name)
        if transcript_name not in self.entries:
            raise GoogleNotFound("Mock transcript not found")
        return list(self.entries[transcript_name])

    # ================================================================ DocsClient
    async def get_document_segments(self, document_id: str) -> Sequence[TranscriptSegment]:
        self._enter("docs.get_document_segments", document_id)
        if document_id not in self.documents:
            raise GoogleNotFound("Mock document not found")
        return list(self.documents[document_id])

    # ================================================================ WorkspaceEventsClient
    async def create_subscription(self, target_resource: str, event_types: Sequence[str],
                                  pubsub_topic: str) -> SubscriptionInfo:
        self._enter("events.create_subscription", target_resource)
        for sub in self.subscriptions.values():
            if sub.target_resource == target_resource:
                return sub  # ALREADY_EXISTS -> existing
        name = f"subscriptions/mocksub{next(self._ids):05d}"
        sub = SubscriptionInfo(name=name, target_resource=target_resource,
                               event_types=tuple(event_types or MEET_EVENT_TYPES),
                               expire_time=self.clock.now() + timedelta(days=7), state="ACTIVE")
        self.subscriptions[name] = sub
        return sub

    async def renew_subscription(self, name: str) -> SubscriptionInfo:
        self._enter("events.renew_subscription", name)
        sub = self.subscriptions.get(name)
        if sub is None:
            raise GoogleNotFound("Mock subscription not found")
        sub = sub.model_copy(update={"expire_time": self.clock.now() + timedelta(days=7)})
        self.subscriptions[name] = sub
        return sub

    async def delete_subscription(self, name: str) -> None:
        self._enter("events.delete_subscription", name)
        self.subscriptions.pop(name, None)
