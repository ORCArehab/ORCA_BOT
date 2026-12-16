"""Stateful simulated Google Workspace, mounted at the HTTP layer with ``respx``.

The simulator implements the documented REST surface the ORCA AI adapters use:

* OAuth 2.0 token endpoint (refresh_token + jwt-bearer grants, ``invalid_grant``), GCE metadata
  token endpoint, Google OIDC certs (v1 PEM / v3 JWK) for request-verification scenarios.
* Calendar v3: events.list (syncToken / pageToken / singleEvents / showDeleted, 410 on stale
  sync token, 400 on forbidden parameter combinations), events.get, events.patch (array
  replace semantics, non-organizer restrictions), events.watch, channels.stop.
* Meet v2: spaces.get (by name or meeting-code alias), conferenceRecords.list (filter
  syntax: space.name / space.meeting_code / start_time / end_time) and get, participants
  list/get, transcripts list/get, transcripts.entries list/get (paged).
* Workspace Events v1: subscriptions create/get/patch/delete/reactivate, operations.get.
* Docs v1 documents.get (Meet transcript doc format), Drive v3 files.get/export (fallback).
* Gmail v1 users.messages.send (raw + upload) — every sent MIME message is decoded.
* Chat v1 spaces.messages.create (``requestId`` idempotency), spaces.members.list,
  spaces.findDirectMessage; People v1 / Admin Directory lookups for member e-mails.

Every API call is authenticated against access tokens issued by the simulated token endpoint
(expiry measured on the test's FrozenClock) and recorded in :attr:`GoogleWorkspaceSim.calls`.
Faults (429 + Retry-After, 403, 404, 5xx, delays, invalid_grant) are scripted per operation.

Response shapes follow the official API references (verified Dec 2026).
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import itertools
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote
from zoneinfo import ZoneInfo

import httpx
import respx

from .errors import google_error, unauthenticated

PACIFIC = ZoneInfo("America/Los_Angeles")
BOT_EMAIL = "orcabot@orcarehab.com"

GOOGLE_HOSTS = (
    "oauth2.googleapis.com",
    "accounts.google.com",
    "www.googleapis.com",
    "meet.googleapis.com",
    "workspaceevents.googleapis.com",
    "docs.googleapis.com",
    "gmail.googleapis.com",
    "chat.googleapis.com",
    "people.googleapis.com",
    "admin.googleapis.com",
    "calendar.googleapis.com",
    "metadata.google.internal",
    "169.254.169.254",
)

MEET_STARTED = "google.workspace.meet.conference.v2.started"
MEET_ENDED = "google.workspace.meet.conference.v2.ended"
MEET_TRANSCRIPT_GENERATED = "google.workspace.meet.transcript.v2.fileGenerated"
INVITEE_ALLOWED_EVENT_TYPES = {MEET_STARTED, MEET_TRANSCRIPT_GENERATED}


# =============================================================================================
# Formatting helpers
# =============================================================================================


def rfc3339(dt: datetime | None) -> str | None:
    """Meet / Workspace Events style: UTC 'Z' with fractional seconds."""
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def cal_datetime(dt: datetime) -> dict[str, str]:
    """Calendar style: local offset + timeZone (as Calendar returns for a Pacific calendar)."""
    return {"dateTime": dt.astimezone(PACIFIC).isoformat(), "timeZone": "America/Los_Angeles"}


def cal_updated(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_ts(value: str) -> datetime:
    v = value.strip().strip('"')
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    # Python handles up to microseconds; trim nanoseconds if present
    m = re.match(r"^(.*\.\d{6})\d*(.*)$", v)
    if m:
        v = m.group(1) + m.group(2)
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def b64url_decode(data: str) -> bytes:
    data = data.strip()
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


# =============================================================================================
# State objects
# =============================================================================================


@dataclass
class SimAttendee:
    email: str
    display_name: str | None = None
    response_status: str = "needsAction"
    organizer: bool = False
    optional: bool = False
    resource: bool = False

    def to_json(self, viewer: str) -> dict[str, Any]:
        d: dict[str, Any] = {"email": self.email, "responseStatus": self.response_status}
        if self.display_name:
            d["displayName"] = self.display_name
        if self.organizer:
            d["organizer"] = True
        if self.email.lower() == viewer.lower():
            d["self"] = True
        if self.optional:
            d["optional"] = True
        if self.resource:
            d["resource"] = True
        return d


@dataclass
class SimAttachment:
    file_id: str
    title: str
    mime_type: str = "application/vnd.google-apps.document"

    def to_json(self) -> dict[str, Any]:
        return {
            "fileUrl": f"https://docs.google.com/document/d/{self.file_id}/edit",
            "title": self.title,
            "mimeType": self.mime_type,
            "iconLink": "https://drive-thirdparty.googleusercontent.com/16/type/"
            "application/vnd.google-apps.document",
            "fileId": self.file_id,
        }


@dataclass
class SimEvent:
    id: str
    ical_uid: str
    summary: str
    organizer_email: str
    start: datetime
    end: datetime
    attendees: list[SimAttendee]
    meeting_code: str | None = None
    status: str = "confirmed"
    recurring_event_id: str | None = None
    original_start: datetime | None = None
    synthetic: bool = True
    attachments: list[SimAttachment] = field(default_factory=list)
    sequence: int = 0
    created: datetime | None = None
    updated: datetime | None = None
    change_seq: int = 0
    description: str | None = None
    recurrence: list[str] | None = None  # only meaningful for the master representation
    creator_email: str | None = None
    extra_private: dict[str, str] = field(default_factory=dict)
    # Meet phone dial-in (tel URI, PIN, regionCode) — only for phone dial-in scenarios.
    dial_in: tuple[str, str, str] | None = None

    def attendee(self, email_: str) -> SimAttendee | None:
        for a in self.attendees:
            if a.email.lower() == email_.lower():
                return a
        return None

    def etag(self) -> str:
        return f'"{3_000_000_000_000_000 + self.change_seq}"'

    def to_json(self, viewer: str, *, minimal_cancelled: bool = False) -> dict[str, Any]:
        if self.status == "cancelled" and minimal_cancelled:
            # Incremental sync returns deleted events with only a few fields.
            d: dict[str, Any] = {
                "kind": "calendar#event",
                "etag": self.etag(),
                "id": self.id,
                "status": "cancelled",
            }
            if self.recurring_event_id:
                d["recurringEventId"] = self.recurring_event_id
                d["originalStartTime"] = cal_datetime(self.original_start or self.start)
            return d
        organizer_self = self.organizer_email.lower() == viewer.lower()
        d = {
            "kind": "calendar#event",
            "etag": self.etag(),
            "id": self.id,
            "status": self.status,
            "htmlLink": f"https://www.google.com/calendar/event?eid={b64url_encode(self.id.encode())}",
            "created": cal_updated(self.created or self.start),
            "updated": cal_updated(self.updated or self.start),
            "summary": self.summary,
            "creator": {"email": self.creator_email or self.organizer_email},
            "organizer": {"email": self.organizer_email,
                          **({"self": True} if organizer_self else {})},
            "start": cal_datetime(self.start),
            "end": cal_datetime(self.end),
            "iCalUID": self.ical_uid,
            "sequence": self.sequence,
            "attendees": [a.to_json(viewer) for a in self.attendees],
            "guestsCanInviteOthers": True,
            "reminders": {"useDefault": True},
            "eventType": "default",
        }
        if self.description:
            d["description"] = self.description
        if self.recurring_event_id:
            d["recurringEventId"] = self.recurring_event_id
            d["originalStartTime"] = cal_datetime(self.original_start or self.start)
        if self.recurrence:
            d["recurrence"] = list(self.recurrence)
        private = dict(self.extra_private)
        if self.synthetic:
            private["orca_synthetic"] = "true"
        if private:
            d["extendedProperties"] = {"private": private}
        if self.meeting_code:
            uri = f"https://meet.google.com/{self.meeting_code}"
            d["hangoutLink"] = uri
            d["conferenceData"] = {
                "entryPoints": [
                    {"entryPointType": "video", "uri": uri, "label": uri.removeprefix("https://")},
                    {"entryPointType": "more",
                     "uri": f"https://tel.meet/{self.meeting_code}?pin=1234567890123",
                     "pin": "1234567890123"},
                    *([{"entryPointType": "phone", "uri": self.dial_in[0],
                        "label": self.dial_in[0].removeprefix("tel:"), "pin": self.dial_in[1],
                        "regionCode": self.dial_in[2]}] if self.dial_in else []),
                ],
                "conferenceSolution": {
                    "key": {"type": "hangoutsMeet"},
                    "name": "Google Meet",
                    "iconUri": "https://fonts.gstatic.com/s/i/productlogos/meet_2020q4/v6/web-512dp/logo_meet_2020q4_color_2x_web_512dp.png",
                },
                "conferenceId": self.meeting_code,
            }
        if self.attachments:
            d["attachments"] = [a.to_json() for a in self.attachments]
        return d


@dataclass
class SimSpace:
    name: str  # spaces/{id}
    meeting_code: str

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "meetingUri": f"https://meet.google.com/{self.meeting_code}",
            "meetingCode": self.meeting_code,
            "config": {"accessType": "TRUSTED", "entryPointAccess": "ALL"},
        }


@dataclass
class SimParticipant:
    name: str
    email: str
    display_name: str
    user_id: str
    earliest_start: datetime
    latest_end: datetime | None = None

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "earliestStartTime": rfc3339(self.earliest_start),
            "signedinUser": {"user": f"users/{self.user_id}", "displayName": self.display_name},
        }
        if self.latest_end:
            d["latestEndTime"] = rfc3339(self.latest_end)
        return d


@dataclass
class SimEntry:
    name: str
    participant: str
    text: str
    start: datetime
    end: datetime
    language: str = "en-US"

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "participant": self.participant,
            "text": self.text,
            "languageCode": self.language,
            "startTime": rfc3339(self.start),
            "endTime": rfc3339(self.end),
        }


@dataclass
class SimTranscript:
    name: str
    state: str  # STARTED | ENDED | FILE_GENERATED
    start: datetime
    end: datetime | None
    entries: list[SimEntry]
    document_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name, "state": self.state,
                             "startTime": rfc3339(self.start)}
        if self.end:
            d["endTime"] = rfc3339(self.end)
        if self.document_id and self.state == "FILE_GENERATED":
            d["docsDestination"] = {
                "document": self.document_id,
                "exportUri": f"https://docs.google.com/document/d/{self.document_id}/edit",
            }
        return d


@dataclass
class SimConference:
    name: str  # conferenceRecords/{id}
    space: SimSpace
    start: datetime
    end: datetime | None
    participants: list[SimParticipant] = field(default_factory=list)
    transcripts: list[SimTranscript] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "startTime": rfc3339(self.start),
            "expireTime": rfc3339(self.start + timedelta(days=30)),
            "space": self.space.name,
        }
        if self.end:
            d["endTime"] = rfc3339(self.end)
        return d


@dataclass
class SimDoc:
    id: str
    title: str
    paragraphs: list[str]

    def to_json(self) -> dict[str, Any]:
        content: list[dict[str, Any]] = [
            {"endIndex": 1, "sectionBreak": {"sectionStyle": {"columnSeparatorStyle": "NONE",
                                                              "contentDirection": "LEFT_TO_RIGHT",
                                                              "sectionType": "CONTINUOUS"}}}
        ]
        idx = 1
        for p in self.paragraphs:
            text = p + "\n"
            start, idx = idx, idx + len(text)
            content.append({
                "startIndex": start,
                "endIndex": idx,
                "paragraph": {
                    "elements": [{"startIndex": start, "endIndex": idx,
                                  "textRun": {"content": text, "textStyle": {}}}],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT",
                                       "direction": "LEFT_TO_RIGHT"},
                },
            })
        return {
            "title": self.title,
            "body": {"content": content},
            "documentStyle": {},
            "revisionId": f"rev-{self.id}",
            "suggestionsViewMode": "SUGGESTIONS_INLINE",
            "documentId": self.id,
        }

    def plain_text(self) -> str:
        return "\n".join(self.paragraphs) + "\n"


@dataclass
class SentEmail:
    gmail_id: str
    raw: bytes
    message: email.message.EmailMessage
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    sender: str
    text: str
    html: str
    headers: dict[str, str]

    @property
    def all_recipients(self) -> list[str]:
        return [*self.to, *self.cc, *self.bcc]


@dataclass
class ChatPost:
    name: str
    space: str
    request_id: str | None
    body: dict[str, Any]
    thread_key: str | None

    @property
    def text(self) -> str:
        return json.dumps(self.body, ensure_ascii=False)


@dataclass
class SimCall:
    op: str
    method: str
    url: str
    path: str
    params: dict[str, list[str]]
    headers: dict[str, str]
    body: Any
    clock_at: datetime
    mono_at: float
    status: int = 0


@dataclass
class Fault:
    op: str  # operation id or "*" ; may also be a regex prefixed with "re:"
    status: int | None = None
    times: int | None = 1  # None = forever
    retry_after: float | None = None
    delay: float = 0.0
    body: dict[str, Any] | None = None
    reason: str | None = None
    message: str | None = None
    crash: BaseException | None = None  # raise into the caller (simulated process death)
    after_success: bool = False  # perform the operation, THEN fail / crash (lost response)
    match: Callable[[SimCall], bool] | None = None

    def matches(self, call: SimCall) -> bool:
        if self.times is not None and self.times <= 0:
            return False
        if self.op.startswith("re:"):
            ok = re.search(self.op[3:], call.op) is not None
        else:
            ok = self.op in ("*", call.op)
        if ok and self.match is not None:
            ok = self.match(call)
        return ok


class SimulatedCrash(BaseException):
    """Raised into the application to emulate an abrupt Cloud Run instance termination.

    Derives from BaseException so that ordinary ``except Exception`` handlers in the
    application do not swallow it (like SIGKILL, the work simply stops)."""


# =============================================================================================
# Simulator
# =============================================================================================


class GoogleWorkspaceSim:
    """In-memory Google Workspace tenant (orcarehab.com) seen from the bot's account."""

    def __init__(self, clock: Any, *, bot_email: str = BOT_EMAIL) -> None:
        self.clock = clock
        self.bot_email = bot_email
        self._ids = itertools.count(1)
        self._change_seq = itertools.count(1)
        self.last_change_seq = 0

        # --- OAuth ---------------------------------------------------------------------
        self.valid_refresh_tokens: set[str] = {"1//sim-refresh-token-initial"}
        self.access_tokens: dict[str, tuple[datetime, str]] = {}  # token -> (expiry, subject)
        self.token_requests: list[dict[str, str]] = []
        self.access_token_ttl = 3599

        # --- Calendar ------------------------------------------------------------------
        self.events: dict[str, SimEvent] = {}
        self.calendar_page_size = 250
        self.min_valid_sync_seq = 0  # sync tokens below this => 410
        self.watch_channels: dict[str, dict[str, Any]] = {}
        self.stopped_channels: list[dict[str, Any]] = []
        self.patches: list[SimCall] = []

        # --- Meet ----------------------------------------------------------------------
        self.spaces: dict[str, SimSpace] = {}  # by name
        self.conferences: dict[str, SimConference] = {}
        self.users: dict[str, str] = {}  # email -> numeric id

        # --- Workspace Events -----------------------------------------------------------
        self.subscriptions: dict[str, dict[str, Any]] = {}
        self.operations: dict[str, dict[str, Any]] = {}

        # --- Docs / Drive ---------------------------------------------------------------
        self.docs: dict[str, SimDoc] = {}
        self.doc_denied: set[str] = set()

        # --- Gmail / Chat ---------------------------------------------------------------
        self.sent_emails: list[SentEmail] = []
        self.chat_spaces: dict[str, list[str]] = {}  # space -> member emails
        self.chat_posts: dict[str, ChatPost] = {}  # by message name
        self.chat_by_request_id: dict[str, ChatPost] = {}
        self.chat_create_attempts: list[SimCall] = []

        # --- OIDC (request-verification scenarios) --------------------------------------
        self.oidc_certs_v1: dict[str, str] = {}
        self.oidc_jwks: list[dict[str, Any]] = []

        # --- bookkeeping -----------------------------------------------------------------
        self.calls: list[SimCall] = []
        self.unhandled: list[str] = []
        self.faults: list[Fault] = []
        self.router: respx.MockRouter | None = None
        self._routes = self._build_routes()

    # ------------------------------------------------------------------ public test API ---

    def now(self) -> datetime:
        return self.clock.now()

    def new_id(self, prefix: str = "") -> str:
        return f"{prefix}{next(self._ids):06d}"

    def user_id(self, email_: str) -> str:
        key = email_.lower()
        if key not in self.users:
            self.users[key] = str(110_000_000_000_000_000_000 + len(self.users) + 1)
        return self.users[key]

    def email_for_user_id(self, uid: str) -> str | None:
        for e, i in self.users.items():
            if i == uid:
                return e
        return None

    def _touch(self, ev: SimEvent) -> None:
        ev.change_seq = next(self._change_seq)
        self.last_change_seq = ev.change_seq
        ev.updated = self.now()

    def new_meeting_code(self) -> str:
        """Meet codes are 10 lowercase letters grouped 3-4-3 (e.g. abc-mnop-xyz)."""
        letters = "abcdefghijklmnopqrstuvwxyz"
        while True:
            raw = uuid.uuid4().int
            s = "".join(letters[(raw >> (5 * i)) % 26] for i in range(10))
            code = f"{s[:3]}-{s[3:7]}-{s[7:]}"
            if all(sp.meeting_code != code for sp in self.spaces.values()):
                return code

    def ensure_space(self, meeting_code: str) -> SimSpace:
        for sp in self.spaces.values():
            if sp.meeting_code == meeting_code:
                return sp
        sp = SimSpace(name=f"spaces/sim{uuid.uuid4().hex[:12]}", meeting_code=meeting_code)
        self.spaces[sp.name] = sp
        return sp

    def add_event(
        self,
        *,
        summary: str,
        organizer: str,
        attendees: list[str | tuple[str, str]],
        start: datetime,
        duration_minutes: int = 30,
        with_meet: bool = True,
        meeting_code: str | None = None,
        synthetic: bool = True,
        include_bot: bool = True,
        event_id: str | None = None,
        description: str | None = None,
    ) -> SimEvent:
        """Organizer creates an event and invites the bot (appears on the bot's calendar)."""
        eid = event_id or f"simevt{uuid.uuid4().hex[:16]}"
        atts = self._mk_attendees(organizer, attendees, include_bot)
        code = (meeting_code or self.new_meeting_code()) if with_meet else None
        if code:
            self.ensure_space(code)
        ev = SimEvent(
            id=eid, ical_uid=f"{eid}@google.com", summary=summary, organizer_email=organizer,
            start=start, end=start + timedelta(minutes=duration_minutes), attendees=atts,
            meeting_code=code, synthetic=synthetic, created=self.now(), description=description,
        )
        self._touch(ev)
        self.events[eid] = ev
        return ev

    def add_recurring_event(
        self,
        *,
        summary: str,
        organizer: str,
        attendees: list[str | tuple[str, str]],
        first_start: datetime,
        count: int,
        interval_days: int = 1,
        duration_minutes: int = 30,
        synthetic: bool = True,
    ) -> list[SimEvent]:
        base = f"simrec{uuid.uuid4().hex[:12]}"
        code = self.new_meeting_code()
        self.ensure_space(code)
        instances: list[SimEvent] = []
        for i in range(count):
            st = first_start + timedelta(days=i * interval_days)
            iid = f"{base}_{st.astimezone(UTC):%Y%m%dT%H%M%SZ}"
            ev = SimEvent(
                id=iid, ical_uid=f"{base}@google.com", summary=summary,
                organizer_email=organizer, start=st, end=st + timedelta(minutes=duration_minutes),
                attendees=self._mk_attendees(organizer, attendees, True), meeting_code=code,
                recurring_event_id=base, original_start=st, synthetic=synthetic,
                created=self.now(),
                recurrence=[f"RRULE:FREQ=DAILY;INTERVAL={interval_days};COUNT={count}"],
            )
            self._touch(ev)
            self.events[iid] = ev
            instances.append(ev)
        return instances

    def _mk_attendees(self, organizer: str, attendees: list[str | tuple[str, str]],
                      include_bot: bool) -> list[SimAttendee]:
        out = [SimAttendee(email=organizer, display_name=_display(organizer),
                           response_status="accepted", organizer=True)]
        for a in attendees:
            em, dn = (a, _display(a)) if isinstance(a, str) else a
            if em.lower() != organizer.lower():
                out.append(SimAttendee(email=em, display_name=dn))
        if include_bot:
            out.append(SimAttendee(email=self.bot_email, display_name="ORCA AI"))
        return out

    def reschedule(self, ev: SimEvent, new_start: datetime, duration_minutes: int | None = None
                   ) -> None:
        dur = (ev.end - ev.start) if duration_minutes is None else timedelta(
            minutes=duration_minutes)
        ev.start, ev.end = new_start, new_start + dur
        ev.sequence += 1
        self._touch(ev)

    def cancel(self, ev: SimEvent) -> None:
        ev.status = "cancelled"
        ev.sequence += 1
        self._touch(ev)

    def update_event(self, ev: SimEvent, **changes: Any) -> None:
        for k, v in changes.items():
            setattr(ev, k, v)
        ev.sequence += 1
        self._touch(ev)

    def remove_bot(self, ev: SimEvent) -> None:
        """Organizer removes the bot: the event disappears from the bot calendar."""
        ev.attendees = [a for a in ev.attendees if a.email.lower() != self.bot_email]
        ev.status = "cancelled"
        self._touch(ev)

    def bot_response(self, ev: SimEvent) -> str | None:
        a = ev.attendee(self.bot_email)
        return a.response_status if a else None

    def invalidate_sync_tokens(self) -> None:
        self.min_valid_sync_seq = self.last_change_seq + 1

    # --- Meet scripting -------------------------------------------------------------------

    def start_conference(self, ev: SimEvent, *, at: datetime | None = None,
                         joiners: list[str] | None = None) -> SimConference:
        assert ev.meeting_code, "event has no Meet link"
        space = self.ensure_space(ev.meeting_code)
        start = at or self.now()
        conf = SimConference(name=f"conferenceRecords/simconf-{uuid.uuid4().hex[:10]}",
                             space=space, start=start, end=None)
        for em in joiners or [a.email for a in ev.attendees
                              if a.email != self.bot_email and not a.resource]:
            conf.participants.append(SimParticipant(
                name=f"{conf.name}/participants/{self.user_id(em)}", email=em,
                display_name=_display(em), user_id=self.user_id(em), earliest_start=start))
        self.conferences[conf.name] = conf
        return conf

    def end_conference(self, conf: SimConference, *, at: datetime | None = None,
                       finalize_transcripts: bool = True) -> None:
        """``finalize_transcripts=False`` models Meet still processing the transcript
        (state stays STARTED, no entries/file yet) after the call has ended."""
        conf.end = at or self.now()
        for p in conf.participants:
            p.latest_end = conf.end
        for t in conf.transcripts:
            if t.state == "STARTED" and finalize_transcripts:
                t.state = "ENDED"
                t.end = conf.end

    def add_transcript(
        self,
        conf: SimConference,
        lines: list[tuple[str, str]],
        *,
        state: str = "FILE_GENERATED",
        with_doc: bool = True,
        start: datetime | None = None,
    ) -> SimTranscript:
        """lines: [(speaker_email, text), ...]."""
        t_start = start or conf.start
        tname = f"{conf.name}/transcripts/simtr-{uuid.uuid4().hex[:8]}"
        entries: list[SimEntry] = []
        cur = t_start + timedelta(seconds=5)
        pmap = {p.email.lower(): p for p in conf.participants}
        for i, (speaker, text) in enumerate(lines, start=1):
            p = pmap.get(speaker.lower())
            if p is None:
                p = SimParticipant(name=f"{conf.name}/participants/{self.user_id(speaker)}",
                                   email=speaker, display_name=_display(speaker),
                                   user_id=self.user_id(speaker), earliest_start=conf.start)
                conf.participants.append(p)
                pmap[speaker.lower()] = p
            nxt = cur + timedelta(seconds=12)
            entries.append(SimEntry(name=f"{tname}/entries/e{i:05d}", participant=p.name,
                                    text=text, start=cur, end=nxt))
            cur = nxt
        doc_id = None
        if with_doc:
            doc_id = f"simdoc{uuid.uuid4().hex[:16]}"
            paras = ["Transcript", "", "Attendees",
                     ", ".join(p.display_name for p in conf.participants), "", "Transcript"]
            for e in entries:
                sp = next(p for p in conf.participants if p.name == e.participant)
                off = e.start - t_start
                paras.append(f"{int(off.total_seconds()) // 3600:02d}:"
                             f"{int(off.total_seconds()) % 3600 // 60:02d}:"
                             f"{int(off.total_seconds()) % 60:02d}")
                paras.append(f"{sp.display_name}: {e.text}")
            paras.append("Meeting ended after 00:30:00 👋")
            self.docs[doc_id] = SimDoc(id=doc_id, title="Transcript", paragraphs=paras)
        tr = SimTranscript(name=tname, state=state, start=t_start,
                           end=conf.end if state != "STARTED" else None, entries=entries,
                           document_id=doc_id)
        conf.transcripts.append(tr)
        return tr

    def finish_transcript(self, tr: SimTranscript) -> None:
        tr.state = "FILE_GENERATED"
        tr.end = tr.end or self.now()

    def attach_transcript_doc(self, ev: SimEvent, tr: SimTranscript, conf: SimConference
                              ) -> SimAttachment:
        """Meet attaches the transcript Doc to the Calendar event (fallback source)."""
        assert tr.document_id
        self.docs[tr.document_id].title = f"{ev.summary} - {conf.start:%Y/%m/%d %H:%M} - Transcript"
        att = SimAttachment(file_id=tr.document_id, title=self.docs[tr.document_id].title)
        ev.attachments.append(att)
        self._touch(ev)
        return att

    # --- Faults -----------------------------------------------------------------------------

    def fault(self, op: str, status: int | None = None, *, times: int | None = 1,
              retry_after: float | None = None, delay: float = 0.0,
              reason: str | None = None, message: str | None = None,
              crash: BaseException | None = None, after_success: bool = False,
              match: Callable[[SimCall], bool] | None = None,
              body: dict[str, Any] | None = None) -> Fault:
        f = Fault(op=op, status=status, times=times, retry_after=retry_after, delay=delay,
                  reason=reason, message=message, crash=crash, after_success=after_success,
                  match=match, body=body)
        self.faults.append(f)
        return f

    def clear_faults(self) -> None:
        self.faults.clear()

    def revoke_refresh_tokens(self) -> None:
        """Simulates the bot's OAuth grant being revoked / expired (invalid_grant)."""
        self.valid_refresh_tokens.clear()
        self.access_tokens.clear()

    def authorize(self, refresh_token: str) -> None:
        self.valid_refresh_tokens.add(refresh_token)

    def expire_access_tokens(self) -> None:
        self.access_tokens.clear()

    # --- Queries for assertions --------------------------------------------------------------

    def calls_for(self, op: str) -> list[SimCall]:
        if op.endswith("*"):
            return [c for c in self.calls if c.op.startswith(op[:-1])]
        return [c for c in self.calls if c.op == op]

    def emails_to(self, address: str) -> list[SentEmail]:
        a = address.lower()
        return [m for m in self.sent_emails if a in (r.lower() for r in m.all_recipients)]

    def api_calls(self) -> list[SimCall]:
        """Calls to Google APIs (excluding token / cert endpoints)."""
        return [c for c in self.calls if not c.op.startswith(("oauth.", "oidc."))]

    # ------------------------------------------------------------------ respx plumbing ---

    def mount(self) -> respx.MockRouter:
        router = respx.mock(assert_all_mocked=True, assert_all_called=False)
        for host in GOOGLE_HOSTS:
            router.route(host=host).mock(side_effect=self._dispatch)
        # Anything else (AI vendors, SMTP relays, arbitrary hosts) is recorded and refused.
        router.route().mock(side_effect=self._unmocked)
        self.router = router
        return router

    def _unmocked(self, request: httpx.Request) -> httpx.Response:
        self.unhandled.append(f"NON-GOOGLE {request.method} {request.url}")
        raise httpx.ConnectError(f"simulator: outbound request to {request.url.host} blocked",
                                 request=request)

    def _build_routes(self) -> list[tuple[str, re.Pattern[str], str, Callable[..., Any]]]:
        R: list[tuple[str, str, str, Callable[..., Any]]] = [
            # OAuth / OIDC
            ("POST", r"^/token$", "oauth.token", self._h_token),
            ("POST", r"^/o/oauth2/token$", "oauth.token", self._h_token),
            ("POST", r"^/oauth2/v4/token$", "oauth.token", self._h_token),
            ("GET", r"^/computeMetadata/v1/instance/service-accounts/[^/]+/token$",
             "oauth.metadata_token", self._h_metadata_token),
            ("GET", r"^/computeMetadata/v1/.*$", "oauth.metadata", self._h_metadata),
            ("GET", r"^/oauth2/v1/certs$", "oidc.certs_v1", self._h_certs_v1),
            ("GET", r"^/oauth2/v3/certs$", "oidc.certs_v3", self._h_certs_v3),
            ("GET", r"^/\.well-known/openid-configuration$", "oidc.discovery", self._h_oidc_disc),
            ("GET", r"^/service_accounts/v1/metadata/x509/(?P<sa>[^/]+)$", "oidc.sa_certs",
             self._h_certs_v1),
            # Calendar v3
            ("GET", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events$", "calendar.events.list",
             self._h_events_list),
            ("POST", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events/watch$",
             "calendar.events.watch", self._h_events_watch),
            ("GET", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events/(?P<eid>[^/]+)/instances$",
             "calendar.events.instances", self._h_events_instances),
            ("GET", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events/(?P<eid>[^/]+)$",
             "calendar.events.get", self._h_events_get),
            ("PATCH", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events/(?P<eid>[^/]+)$",
             "calendar.events.patch", self._h_events_patch),
            ("PUT", r"^/calendar/v3/calendars/(?P<cal>[^/]+)/events/(?P<eid>[^/]+)$",
             "calendar.events.update", self._h_events_update),
            ("POST", r"^/calendar/v3/channels/stop$", "calendar.channels.stop",
             self._h_channels_stop),
            # Meet v2
            ("GET", r"^/v2/spaces/(?P<sid>[^/:]+)$", "meet.spaces.get", self._h_space_get),
            ("GET", r"^/v2/conferenceRecords$", "meet.conferenceRecords.list", self._h_conf_list),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)$", "meet.conferenceRecords.get",
             self._h_conf_get),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/participants$",
             "meet.participants.list", self._h_part_list),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/participants/(?P<p>[^/]+)$",
             "meet.participants.get", self._h_part_get),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/transcripts$", "meet.transcripts.list",
             self._h_tr_list),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/transcripts/(?P<t>[^/]+)$",
             "meet.transcripts.get", self._h_tr_get),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/transcripts/(?P<t>[^/]+)/entries$",
             "meet.entries.list", self._h_entries_list),
            ("GET",
             r"^/v2/conferenceRecords/(?P<c>[^/]+)/transcripts/(?P<t>[^/]+)/entries/(?P<e>[^/]+)$",
             "meet.entries.get", self._h_entry_get),
            ("GET", r"^/v2/conferenceRecords/(?P<c>[^/]+)/recordings$", "meet.recordings.list",
             self._h_empty_recordings),
            # Workspace Events v1
            ("POST", r"^/v1/subscriptions$", "events.subscriptions.create", self._h_sub_create),
            ("GET", r"^/v1/subscriptions$", "events.subscriptions.list", self._h_sub_list),
            ("GET", r"^/v1/subscriptions/(?P<s>[^/:]+)$", "events.subscriptions.get",
             self._h_sub_get),
            ("PATCH", r"^/v1/subscriptions/(?P<s>[^/:]+)$", "events.subscriptions.patch",
             self._h_sub_patch),
            ("DELETE", r"^/v1/subscriptions/(?P<s>[^/:]+)$", "events.subscriptions.delete",
             self._h_sub_delete),
            ("POST", r"^/v1/subscriptions/(?P<s>[^/:]+):reactivate$",
             "events.subscriptions.reactivate", self._h_sub_reactivate),
            ("GET", r"^/v1/operations/(?P<o>[^/]+)$", "events.operations.get", self._h_op_get),
            # Docs / Drive
            ("GET", r"^/v1/documents/(?P<d>[^/]+)$", "docs.documents.get", self._h_doc_get),
            ("GET", r"^/drive/v3/files/(?P<d>[^/]+)/export$", "drive.files.export",
             self._h_drive_export),
            ("GET", r"^/drive/v3/files/(?P<d>[^/]+)$", "drive.files.get", self._h_drive_get),
            # Gmail
            ("POST", r"^/gmail/v1/users/(?P<u>[^/]+)/messages/send$", "gmail.messages.send",
             self._h_gmail_send),
            ("POST", r"^/upload/gmail/v1/users/(?P<u>[^/]+)/messages/send$",
             "gmail.messages.send", self._h_gmail_send),
            # Chat
            ("POST", r"^/v1/spaces/(?P<sp>[^/:]+)/messages$", "chat.messages.create",
             self._h_chat_create),
            ("GET", r"^/v1/spaces/(?P<sp>[^/:]+)/members$", "chat.members.list",
             self._h_chat_members),
            ("GET", r"^/v1/spaces:findDirectMessage$", "chat.spaces.findDirectMessage",
             self._h_chat_find_dm),
            ("POST", r"^/v1/spaces:setup$", "chat.spaces.setup", self._h_chat_setup),
            # People / Admin directory (member e-mail resolution)
            ("GET", r"^/v1/people/(?P<pid>[^/:]+)$", "people.get", self._h_people_get),
            ("GET", r"^/admin/directory/v1/users/(?P<uk>[^/]+)$", "admin.users.get",
             self._h_admin_user),
        ]
        return [(m, re.compile(p), op, h) for m, p, op, h in R]

    def _op_for(self, request: httpx.Request) -> tuple[str, Callable[..., Any] | None,
                                                         dict[str, str]]:
        path = unquote(request.url.path)
        host = request.url.host
        for method, pat, op, handler in self._routes:
            if method != request.method:
                continue
            m = pat.match(path)
            if not m:
                continue
            # host disambiguation for /v1/... paths shared by several APIs
            if op.startswith("events.") and host != "workspaceevents.googleapis.com":
                continue
            if op.startswith("docs.") and host != "docs.googleapis.com":
                continue
            if op.startswith("chat.") and host != "chat.googleapis.com":
                continue
            if op.startswith("people.") and host != "people.googleapis.com":
                continue
            return op, handler, m.groupdict()
        return "unhandled", None, {}

    async def _dispatch(self, request: httpx.Request) -> httpx.Response:
        op, handler, groups = self._op_for(request)
        params = parse_qs(request.url.query.decode() if isinstance(request.url.query, bytes)
                          else str(request.url.query), keep_blank_values=True)
        body: Any = None
        raw = request.content
        ctype = request.headers.get("content-type", "")
        if raw:
            if "json" in ctype:
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = raw
            elif "x-www-form-urlencoded" in ctype:
                body = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            else:
                body = raw
        call = SimCall(op=op, method=request.method, url=str(request.url),
                       path=unquote(request.url.path), params=params,
                       headers={k.lower(): v for k, v in request.headers.items()}, body=body,
                       clock_at=self.now(), mono_at=time.monotonic())
        self.calls.append(call)
        if handler is None:
            self.unhandled.append(f"{request.method} {request.url}")
            call.status = 404
            return google_error(404, f"Simulator: no route for {request.method} "
                                     f"{request.url.host}{request.url.path}")

        # Scripted faults (before the operation)
        for f in self.faults:
            if f.after_success or not f.matches(call):
                continue
            if f.times is not None:
                f.times -= 1
            if f.delay:
                await asyncio.sleep(f.delay)
            if f.crash is not None:
                raise f.crash
            if f.status is not None:
                call.status = f.status
                return self._fault_response(f)
            break  # pure delay

        # Authentication (everything except token/cert/metadata endpoints)
        if not op.startswith(("oauth.", "oidc.")):
            auth = request.headers.get("authorization", "")
            tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            info = self.access_tokens.get(tok)
            if info is None or info[0] <= self.now():
                call.status = 401
                return unauthenticated()

        resp = handler(call, **groups)
        if asyncio.iscoroutine(resp):
            resp = await resp
        call.status = resp.status_code

        for f in self.faults:
            if not f.after_success or not f.matches(call):
                continue
            if f.times is not None:
                f.times -= 1
            if f.crash is not None:
                raise f.crash
            if f.status is not None:
                call.status = f.status
                return self._fault_response(f)
        return resp

    def _fault_response(self, f: Fault) -> httpx.Response:
        headers: dict[str, str] = {}
        if f.retry_after is not None:
            headers["retry-after"] = str(int(f.retry_after) if float(f.retry_after).is_integer()
                                         else f.retry_after)
        if f.body is not None:
            return httpx.Response(f.status or 500, json=f.body, headers=headers)
        reason = f.reason
        if reason is None and f.status == 429:
            reason = "rateLimitExceeded"
        msg = f.message
        if msg is None and f.status == 429:
            msg = "Quota exceeded for quota metric 'Queries' and limit 'Queries per minute'."
        assert f.status is not None
        return google_error(f.status, msg, reason=reason, headers=headers)

    # ------------------------------------------------------------------ OAuth handlers ---

    def issue_access_token(self, subject: str = "bot") -> str:
        tok = f"ya29.sim-{subject}-{uuid.uuid4().hex}"
        self.access_tokens[tok] = (self.now() + timedelta(seconds=self.access_token_ttl), subject)
        return tok

    def _h_token(self, call: SimCall) -> httpx.Response:
        form = call.body if isinstance(call.body, dict) else {}
        if not form and isinstance(call.body, bytes):
            form = {k: v[0] for k, v in parse_qs(call.body.decode()).items()}
        self.token_requests.append(dict(form))
        grant = form.get("grant_type", "")
        if grant == "refresh_token":
            if form.get("refresh_token") not in self.valid_refresh_tokens:
                return httpx.Response(400, json={"error": "invalid_grant",
                                                 "error_description":
                                                     "Token has been expired or revoked."})
            return httpx.Response(200, json={
                "access_token": self.issue_access_token("bot"), "expires_in":
                    self.access_token_ttl, "scope": " ".join(SCOPES), "token_type": "Bearer"})
        if grant == "urn:ietf:params:oauth:grant-type:jwt-bearer":
            return httpx.Response(200, json={
                "access_token": self.issue_access_token("service-account"),
                "expires_in": self.access_token_ttl, "token_type": "Bearer"})
        return httpx.Response(400, json={"error": "unsupported_grant_type",
                                         "error_description": f"Invalid grant_type: {grant}"})

    def _h_metadata_token(self, call: SimCall, **_: str) -> httpx.Response:
        if call.headers.get("metadata-flavor") != "Google":
            return httpx.Response(403, text="Missing Metadata-Flavor:Google header.")
        return httpx.Response(200, json={"access_token": self.issue_access_token("cloud-run-sa"),
                                         "expires_in": self.access_token_ttl,
                                         "token_type": "Bearer"})

    def _h_metadata(self, call: SimCall) -> httpx.Response:
        if call.headers.get("metadata-flavor") != "Google":
            return httpx.Response(403, text="Missing Metadata-Flavor:Google header.")
        if call.path.endswith("/project/project-id"):
            return httpx.Response(200, text="orca-ai-test")
        if call.path.endswith("/email"):
            return httpx.Response(200, text="orca-ai-run@orca-ai-test.iam.gserviceaccount.com")
        return httpx.Response(404, text="not found")

    def _h_certs_v1(self, call: SimCall, **_: str) -> httpx.Response:
        return httpx.Response(200, json=self.oidc_certs_v1,
                              headers={"cache-control": "public, max-age=19000"})

    def _h_certs_v3(self, call: SimCall) -> httpx.Response:
        return httpx.Response(200, json={"keys": self.oidc_jwks},
                              headers={"cache-control": "public, max-age=19000"})

    def _h_oidc_disc(self, call: SimCall) -> httpx.Response:
        return httpx.Response(200, json={
            "issuer": "https://accounts.google.com",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
            "id_token_signing_alg_values_supported": ["RS256"],
        })

    # --------------------------------------------------------------- Calendar handlers ---

    def _bot_calendar(self, cal: str) -> bool:
        return cal in ("primary", self.bot_email)

    def _visible(self, ev: SimEvent) -> bool:
        return ev.attendee(self.bot_email) is not None or ev.status == "cancelled"

    def _h_events_list(self, call: SimCall, cal: str) -> httpx.Response:
        if not self._bot_calendar(cal):
            return google_error(404, "Not Found", reason="notFound")
        p = {k: v[-1] for k, v in call.params.items()}
        sync_token = p.get("syncToken")
        forbidden = {"iCalUID", "orderBy", "privateExtendedProperty", "q",
                     "sharedExtendedProperty", "timeMin", "timeMax", "updatedMin"}
        if sync_token and forbidden & set(p):
            return google_error(400, "Sync token cannot be used with other request "
                                     f"restrictions: {sorted(forbidden & set(p))}",
                                reason="invalid")
        single = p.get("singleEvents", "false").lower() == "true"
        if p.get("orderBy") == "startTime" and not single:
            return google_error(400, "The requested ordering is not available for the "
                                     "particular query.", reason="invalid")
        # Google may return fewer items than maxResults; the sim pages at calendar_page_size
        page_size = min(int(p.get("maxResults", 250)), self.calendar_page_size, 2500)
        since = 0
        if sync_token:
            m = re.match(r"^sim-sync-(\d+)$", sync_token)
            if not m or int(m.group(1)) < self.min_valid_sync_seq:
                return google_error(410, "Sync token is no longer valid, a full sync is "
                                         "required.", reason="fullSyncRequired", status="GONE")
            since = int(m.group(1))
        show_deleted = bool(sync_token) or p.get("showDeleted", "false").lower() == "true"
        time_min = parse_ts(p["timeMin"]) if "timeMin" in p else None
        time_max = parse_ts(p["timeMax"]) if "timeMax" in p else None

        candidates = [e for e in self.events.values() if e.change_seq > since]
        if not show_deleted:
            candidates = [e for e in candidates if e.status != "cancelled"]
        candidates = [e for e in candidates
                      if e.attendee(self.bot_email) is not None or e.status == "cancelled"]
        if time_min:
            candidates = [e for e in candidates if e.end > time_min]
        if time_max:
            candidates = [e for e in candidates if e.start < time_max]
        if p.get("privateExtendedProperty"):
            k, _, v = p["privateExtendedProperty"].partition("=")
            candidates = [e for e in candidates if (k == "orca_synthetic" and e.synthetic
                                                    and v == "true")
                          or e.extra_private.get(k) == v]

        items: list[dict[str, Any]]
        if single:
            ordered = sorted(candidates, key=lambda e: (e.start, e.id))
            items = [e.to_json(self.bot_email, minimal_cancelled=bool(sync_token))
                     for e in ordered]
        else:
            items = []
            seen: set[str] = set()
            for e in sorted(candidates, key=lambda e: (e.start, e.id)):
                if e.recurring_event_id:
                    if e.recurring_event_id in seen:
                        continue
                    seen.add(e.recurring_event_id)
                    master = self._master_json(e.recurring_event_id)
                    items.append(master)
                else:
                    items.append(e.to_json(self.bot_email, minimal_cancelled=bool(sync_token)))

        offset = int(p.get("pageToken", "sim-page-0").removeprefix("sim-page-") or 0)
        page = items[offset:offset + page_size]
        body: dict[str, Any] = {
            "kind": "calendar#events",
            "etag": f'"p{self.last_change_seq}"',
            "summary": self.bot_email,
            "description": "",
            "updated": cal_updated(self.now()),
            "timeZone": "America/Los_Angeles",
            "accessRole": "owner",
            "defaultReminders": [{"method": "popup", "minutes": 10}],
            "items": page,
        }
        if offset + page_size < len(items):
            body["nextPageToken"] = f"sim-page-{offset + page_size}"
        else:
            body["nextSyncToken"] = f"sim-sync-{self.last_change_seq}"
        return httpx.Response(200, json=body)

    def _master_json(self, rec_id: str) -> dict[str, Any]:
        insts = sorted([e for e in self.events.values() if e.recurring_event_id == rec_id],
                       key=lambda e: e.start)
        first = insts[0]
        d = first.to_json(self.bot_email)
        d["id"] = rec_id
        d.pop("recurringEventId", None)
        d.pop("originalStartTime", None)
        d["recurrence"] = first.recurrence or []
        return d

    def _h_events_instances(self, call: SimCall, cal: str, eid: str) -> httpx.Response:
        insts = sorted([e for e in self.events.values() if e.recurring_event_id == eid],
                       key=lambda e: e.start)
        if not insts:
            return google_error(404, "Not Found", reason="notFound")
        return httpx.Response(200, json={"kind": "calendar#events",
                                         "items": [e.to_json(self.bot_email) for e in insts]})

    def _h_events_get(self, call: SimCall, cal: str, eid: str) -> httpx.Response:
        ev = self.events.get(eid)
        if ev is None:
            if any(e.recurring_event_id == eid for e in self.events.values()):
                return httpx.Response(200, json=self._master_json(eid))
            return google_error(404, "Not Found", reason="notFound")
        if not self._visible(ev):
            return google_error(404, "Not Found", reason="notFound")
        return httpx.Response(200, json=ev.to_json(self.bot_email))

    def _h_events_patch(self, call: SimCall, cal: str, eid: str) -> httpx.Response:
        self.patches.append(call)
        ev = self.events.get(eid)
        if ev is None or not self._visible(ev) or ev.status == "cancelled":
            return google_error(404, "Not Found", reason="notFound")
        if_match = call.headers.get("if-match")
        if if_match and if_match != ev.etag():
            return google_error(412, "Precondition Failed", reason="conditionNotMet",
                                status="FAILED_PRECONDITION")
        body = call.body if isinstance(call.body, dict) else {}
        is_organizer = ev.organizer_email.lower() == self.bot_email
        if not is_organizer:
            # Non-organizer attendees may only change their own attendee entry.
            for key in body:
                if key not in ("attendees", "attendeesOmitted", "reminders",
                               "extendedProperties", "colorId", "transparency"):
                    return google_error(403, "You need to have writer access to this calendar.",
                                        reason="forbiddenForNonOrganizer")
            if "attendees" in body:
                new = body["attendees"] or []
                omitted = bool(body.get("attendeesOmitted"))
                by_email = {a.get("email", "").lower(): a for a in new}
                if not omitted:
                    old_emails = {a.email.lower() for a in ev.attendees}
                    if set(by_email) != old_emails:
                        # Real Google: an attendee cannot add/remove guests -> forbidden.
                        return google_error(403, "You need to have writer access to this "
                                                 "calendar.", reason="forbiddenForNonOrganizer")
                    for a in ev.attendees:
                        na = by_email[a.email.lower()]
                        if a.email.lower() != self.bot_email and na.get(
                                "responseStatus", a.response_status) != a.response_status:
                            return google_error(403, "Cannot change another attendee's "
                                                     "response.",
                                                reason="forbiddenForNonOrganizer")
                me = by_email.get(self.bot_email)
                if me and me.get("responseStatus"):
                    bot = ev.attendee(self.bot_email)
                    assert bot is not None
                    bot.response_status = me["responseStatus"]
            self._touch(ev)
            return httpx.Response(200, json=ev.to_json(self.bot_email))
        return google_error(403, "organizer patch not simulated")

    def _h_events_update(self, call: SimCall, cal: str, eid: str) -> httpx.Response:
        self.patches.append(call)
        return google_error(403, "You need to have writer access to this calendar.",
                            reason="forbiddenForNonOrganizer")

    def _h_events_watch(self, call: SimCall, cal: str) -> httpx.Response:
        body = call.body if isinstance(call.body, dict) else {}
        if body.get("type") not in ("web_hook", "webhook"):
            return google_error(400, "Invalid channel type", reason="invalid")
        if not str(body.get("address", "")).startswith("https://"):
            return google_error(400, "WebHook callback must be HTTPS: "
                                     f"{body.get('address')}", reason="push.webhookUrlNotHttps")
        cid = body.get("id")
        if not cid:
            return google_error(400, "Missing channel id", reason="required")
        if cid in self.watch_channels:
            return google_error(400, f"Channel id {cid} not unique", reason="channelIdNotUnique")
        ttl = None
        if isinstance(body.get("params"), dict) and body["params"].get("ttl"):
            ttl = int(body["params"]["ttl"])
        exp_ms = int((self.now() + timedelta(seconds=min(ttl or 604800, 2_592_000)))
                     .timestamp() * 1000)
        if body.get("expiration"):
            exp_ms = min(exp_ms, int(body["expiration"]))
        rid = f"simres-{uuid.uuid4().hex[:20]}"
        ch = {"kind": "api#channel", "id": cid, "resourceId": rid,
              "resourceUri": f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events"
                             "?alt=json",
              "expiration": str(exp_ms), "token": body.get("token"),
              "address": body.get("address"), "message_number": 0, "active": True}
        self.watch_channels[cid] = ch
        out = {k: v for k, v in ch.items() if k in ("kind", "id", "resourceId", "resourceUri",
                                                    "expiration", "token") and v is not None}
        return httpx.Response(200, json=out)

    def _h_channels_stop(self, call: SimCall) -> httpx.Response:
        body = call.body if isinstance(call.body, dict) else {}
        ch = self.watch_channels.get(body.get("id", ""))
        if ch is None or ch["resourceId"] != body.get("resourceId"):
            return google_error(404, "Channel not found for project", reason="notFound")
        ch["active"] = False
        self.stopped_channels.append(ch)
        return httpx.Response(204)

    # ---------------------------------------------------------------------- Meet handlers --

    def _h_space_get(self, call: SimCall, sid: str) -> httpx.Response:
        sp = self.spaces.get(f"spaces/{sid}")
        if sp is None:
            for s in self.spaces.values():
                if s.meeting_code == sid:
                    sp = s
        if sp is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=sp.to_json())

    def _h_conf_list(self, call: SimCall) -> httpx.Response:
        p = {k: v[-1] for k, v in call.params.items()}
        recs = list(self.conferences.values())
        flt = p.get("filter", "").strip()
        if flt:
            try:
                recs = [r for r in recs if _conf_filter(flt)(r)]
            except ValueError as exc:
                return google_error(400, f"Invalid filter: {exc}")
        recs.sort(key=lambda r: r.start, reverse=True)
        return _paged(call, "conferenceRecords", [r.to_json() for r in recs], 25, 100)

    def _conf(self, c: str) -> SimConference | None:
        return self.conferences.get(f"conferenceRecords/{c}")

    def _h_conf_get(self, call: SimCall, c: str) -> httpx.Response:
        conf = self._conf(c)
        if conf is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=conf.to_json())

    def _h_part_list(self, call: SimCall, c: str) -> httpx.Response:
        conf = self._conf(c)
        if conf is None:
            return google_error(404, "Requested entity was not found.")
        return _paged(call, "participants", [p.to_json() for p in conf.participants], 100, 250,
                      total=True)

    def _h_part_get(self, call: SimCall, c: str, p: str) -> httpx.Response:
        conf = self._conf(c)
        part = next((x for x in (conf.participants if conf else [])
                     if x.name.endswith(f"/participants/{p}")), None)
        if part is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=part.to_json())

    def _h_tr_list(self, call: SimCall, c: str) -> httpx.Response:
        conf = self._conf(c)
        if conf is None:
            return google_error(404, "Requested entity was not found.")
        return _paged(call, "transcripts", [t.to_json() for t in conf.transcripts], 10, 100)

    def _transcript(self, c: str, t: str) -> SimTranscript | None:
        conf = self._conf(c)
        if conf is None:
            return None
        return next((x for x in conf.transcripts if x.name.endswith(f"/transcripts/{t}")), None)

    def _h_tr_get(self, call: SimCall, c: str, t: str) -> httpx.Response:
        tr = self._transcript(c, t)
        if tr is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=tr.to_json())

    def _h_entries_list(self, call: SimCall, c: str, t: str) -> httpx.Response:
        tr = self._transcript(c, t)
        if tr is None:
            return google_error(404, "Requested entity was not found.")
        if tr.state == "STARTED":
            return _paged(call, "transcriptEntries", [], 10, 100)
        return _paged(call, "transcriptEntries", [e.to_json() for e in tr.entries], 10, 100)

    def _h_entry_get(self, call: SimCall, c: str, t: str, e: str) -> httpx.Response:
        tr = self._transcript(c, t)
        ent = next((x for x in (tr.entries if tr else []) if x.name.endswith(f"/entries/{e}")),
                   None)
        if ent is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=ent.to_json())

    def _h_empty_recordings(self, call: SimCall, c: str) -> httpx.Response:
        return httpx.Response(200, json={})

    # ------------------------------------------------------------ Workspace Events ---------

    def _sub_json(self, s: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in s.items() if not k.startswith("_")}

    def _op(self, kind: str, response: dict[str, Any] | None) -> dict[str, Any]:
        name = f"operations/simop-{uuid.uuid4().hex[:12]}"
        op = {"name": name, "metadata": {"@type": "type.googleapis.com/google.apps.events."
                                                  f"subscriptions.v1.{kind}Metadata"},
              "done": True}
        if response is not None:
            op["response"] = {"@type": "type.googleapis.com/google.apps.events.subscriptions."
                                       "v1.Subscription", **response}
        else:
            op["response"] = {"@type": "type.googleapis.com/google.protobuf.Empty"}
        self.operations[name] = op
        return op

    def _h_sub_create(self, call: SimCall) -> httpx.Response:
        body = call.body if isinstance(call.body, dict) else {}
        target = body.get("targetResource", "")
        types = list(body.get("eventTypes") or [])
        topic = (body.get("notificationEndpoint") or {}).get("pubsubTopic")
        if not target or not types or not topic:
            return google_error(400, "targetResource, eventTypes and "
                                     "notificationEndpoint.pubsubTopic are required")
        if not re.match(r"^projects/[^/]+/topics/[^/]+$", topic):
            return google_error(400, f"Invalid Pub/Sub topic: {topic}")
        m = re.match(r"^//meet\.googleapis\.com/spaces/([^/]+)$", target)
        if not m:
            return google_error(400, f"Unsupported target resource {target}")
        if f"spaces/{m.group(1)}" not in self.spaces:
            return google_error(404, "Target resource not found")
        bad = [t for t in types if t not in INVITEE_ALLOWED_EVENT_TYPES]
        if bad:
            return google_error(403, f"The caller does not have permission to subscribe to "
                                     f"{bad} on {target} (not the meeting space owner).")
        if (body.get("payloadOptions") or {}).get("includeResource"):
            return google_error(400, "includeResource is not supported for Meet events")
        for s in self.subscriptions.values():
            if s["targetResource"] == target and s["state"] == "ACTIVE" and set(
                    s["eventTypes"]) & set(types):
                return google_error(409, "Subscription already exists.", details=[{
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "SUBSCRIPTION_ALREADY_EXISTS",
                    "domain": "workspaceevents.googleapis.com",
                    "metadata": {"current_subscription": s["name"]}}])
        if call.params.get("validateOnly", ["false"])[-1] == "true":
            return httpx.Response(200, json=self._op("CreateSubscription", None))
        sid = f"simsub-{uuid.uuid4().hex[:16]}"
        now = self.now()
        sub = {
            "name": f"subscriptions/{sid}", "uid": uuid.uuid4().hex,
            "targetResource": target, "eventTypes": types,
            "payloadOptions": body.get("payloadOptions") or {},
            "notificationEndpoint": {"pubsubTopic": topic},
            "state": "ACTIVE", "authority": f"users/{self.user_id(self.bot_email)}",
            "createTime": rfc3339(now), "updateTime": rfc3339(now),
            "expireTime": rfc3339(now + timedelta(days=7)), "etag": f'"{uuid.uuid4().hex[:8]}"',
            "reconciling": False,
        }
        self.subscriptions[sub["name"]] = sub
        return httpx.Response(200, json=self._op("CreateSubscription", self._sub_json(sub)))

    def _h_sub_list(self, call: SimCall) -> httpx.Response:
        return httpx.Response(200, json={"subscriptions": [
            self._sub_json(s) for s in self.subscriptions.values() if s["state"] != "DELETED"]})

    def _h_sub_get(self, call: SimCall, s: str) -> httpx.Response:
        sub = self.subscriptions.get(f"subscriptions/{s}")
        if sub is None or sub["state"] == "DELETED":
            return google_error(404, "Subscription not found.")
        return httpx.Response(200, json=self._sub_json(sub))

    def _h_sub_patch(self, call: SimCall, s: str) -> httpx.Response:
        sub = self.subscriptions.get(f"subscriptions/{s}")
        if sub is None or sub["state"] == "DELETED":
            return google_error(404, "Subscription not found.")
        mask = call.params.get("updateMask", [""])[-1]
        body = call.body if isinstance(call.body, dict) else {}
        if not mask and not body:
            return google_error(400, "update_mask is required")
        now = self.now()
        if "ttl" in mask or "expire_time" in mask or "expireTime" in mask or "ttl" in body:
            ttl = str(body.get("ttl", "0s")).rstrip("s")
            secs = float(ttl or 0)
            sub["expireTime"] = rfc3339(now + (timedelta(days=7) if secs == 0
                                               else timedelta(seconds=min(secs, 7 * 86400))))
        sub["updateTime"] = rfc3339(now)
        return httpx.Response(200, json=self._op("UpdateSubscription", self._sub_json(sub)))

    def _h_sub_delete(self, call: SimCall, s: str) -> httpx.Response:
        sub = self.subscriptions.get(f"subscriptions/{s}")
        if sub is None or sub["state"] == "DELETED":
            return google_error(404, "Subscription not found.")
        sub["state"] = "DELETED"
        return httpx.Response(200, json=self._op("DeleteSubscription", None))

    def _h_sub_reactivate(self, call: SimCall, s: str) -> httpx.Response:
        sub = self.subscriptions.get(f"subscriptions/{s}")
        if sub is None:
            return google_error(404, "Subscription not found.")
        sub["state"] = "ACTIVE"
        return httpx.Response(200, json=self._op("ReactivateSubscription", self._sub_json(sub)))

    def _h_op_get(self, call: SimCall, o: str) -> httpx.Response:
        op = self.operations.get(f"operations/{o}")
        if op is None:
            return google_error(404, "Operation not found.")
        return httpx.Response(200, json=op)

    # ---------------------------------------------------------------- Docs / Drive ---------

    def _h_doc_get(self, call: SimCall, d: str) -> httpx.Response:
        if d in self.doc_denied:
            return google_error(403, "The caller does not have permission")
        doc = self.docs.get(d)
        if doc is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json=doc.to_json())

    def _h_drive_get(self, call: SimCall, d: str) -> httpx.Response:
        if d in self.doc_denied:
            return google_error(404, f"File not found: {d}.", reason="notFound")
        doc = self.docs.get(d)
        if doc is None:
            return google_error(404, f"File not found: {d}.", reason="notFound")
        return httpx.Response(200, json={"kind": "drive#file", "id": d, "name": doc.title,
                                         "mimeType": "application/vnd.google-apps.document"})

    def _h_drive_export(self, call: SimCall, d: str) -> httpx.Response:
        if d in self.doc_denied or d not in self.docs:
            return google_error(404, f"File not found: {d}.", reason="notFound")
        mime = call.params.get("mimeType", ["text/plain"])[-1]
        if mime != "text/plain":
            return google_error(400, "Export only supports text/plain in the simulator")
        return httpx.Response(200, content=("﻿" + self.docs[d].plain_text()).encode(),
                              headers={"content-type": "text/plain"})

    # ------------------------------------------------------------------------ Gmail -------

    def _h_gmail_send(self, call: SimCall, u: str) -> httpx.Response:
        if u not in ("me", self.bot_email):
            return google_error(403, "Delegation denied for " + self.bot_email)
        raw: bytes
        if isinstance(call.body, dict):
            if "raw" not in call.body:
                return google_error(400, "Invalid argument: 'raw' RFC822 payload message "
                                         "string or uploading message via /upload/* URL "
                                         "required")
            raw = b64url_decode(call.body["raw"])
        elif isinstance(call.body, bytes):
            raw = call.body
        else:
            return google_error(400, "Recipient address required")
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        assert isinstance(msg, email.message.EmailMessage)

        def addrs(h: str) -> list[str]:
            vals = msg.get_all(h) or []
            return [a.addr_spec.lower() for v in vals for a in getattr(v, "addresses", ())]

        to, cc, bcc = addrs("To"), addrs("Cc"), addrs("Bcc")
        if not (to or cc or bcc):
            return google_error(400, "Invalid To header", reason="invalidArgument")
        text = html = ""
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain":
                text += str(part.get_content())
            elif ctype == "text/html":
                html += str(part.get_content())
        gid = f"18c{uuid.uuid4().hex[:13]}"
        sent = SentEmail(gmail_id=gid, raw=raw, message=msg, to=to, cc=cc, bcc=bcc,
                         subject=str(msg.get("Subject", "")), sender=str(msg.get("From", "")),
                         text=text, html=html, headers={k: str(v) for k, v in msg.items()})
        self.sent_emails.append(sent)
        return httpx.Response(200, json={"id": gid, "threadId": gid, "labelIds": ["SENT"]})

    # ------------------------------------------------------------------------- Chat -------

    def _h_chat_create(self, call: SimCall, sp: str) -> httpx.Response:
        self.chat_create_attempts.append(call)
        space = f"spaces/{sp}"
        if space not in self.chat_spaces:
            return google_error(404, f"Space {space} not found or the app is not a member.")
        rid = call.params.get("requestId", [None])[-1]
        if rid and rid in self.chat_by_request_id:
            existing = self.chat_by_request_id[rid]
            return httpx.Response(200, json=self._chat_json(existing))
        body = call.body if isinstance(call.body, dict) else {}
        if not body.get("text") and not body.get("cardsV2") and not body.get("cards"):
            return google_error(400, "Message cannot be empty. Discarding message.")
        thread_key = call.params.get("threadKey", [None])[-1] or (
            (body.get("thread") or {}).get("threadKey"))
        mname = f"{space}/messages/sim{uuid.uuid4().hex[:10]}.sim{uuid.uuid4().hex[:6]}"
        post = ChatPost(name=mname, space=space, request_id=rid, body=body,
                        thread_key=thread_key)
        self.chat_posts[mname] = post
        if rid:
            self.chat_by_request_id[rid] = post
        return httpx.Response(200, json=self._chat_json(post))

    def _chat_json(self, post: ChatPost) -> dict[str, Any]:
        return {"name": post.name,
                "sender": {"name": "users/app", "type": "BOT", "displayName": "ORCA AI"},
                "createTime": rfc3339(self.now()), "text": post.body.get("text", ""),
                "thread": {"name": f"{post.space}/threads/{uuid.uuid4().hex[:8]}"},
                "space": {"name": post.space}, "argumentText": post.body.get("text", "")}

    def _h_chat_members(self, call: SimCall, sp: str) -> httpx.Response:
        space = f"spaces/{sp}"
        if space not in self.chat_spaces:
            return google_error(404, f"Space {space} not found.")
        mems = []
        for em in self.chat_spaces[space]:
            uid = self.user_id(em)
            mems.append({"name": f"{space}/members/{uid}", "state": "JOINED",
                         "role": "ROLE_MEMBER",
                         "member": {"name": f"users/{uid}", "displayName": _display(em),
                                    "type": "HUMAN", "domainId": "simdomain"},
                         "createTime": rfc3339(self.now())})
        return _paged(call, "memberships", mems, 100, 1000)

    def _h_chat_find_dm(self, call: SimCall) -> httpx.Response:
        name = call.params.get("name", [""])[-1]
        em = name.removeprefix("users/")
        if "@" not in em:
            em = self.email_for_user_id(em) or ""
        if not em:
            return google_error(404, "Direct message space not found.")
        space = f"spaces/dm-{self.user_id(em)}"
        self.chat_spaces.setdefault(space, [em])
        return httpx.Response(200, json={"name": space, "spaceType": "DIRECT_MESSAGE",
                                         "singleUserBotDm": True})

    def _h_chat_setup(self, call: SimCall) -> httpx.Response:
        return google_error(403, "spaces.setup is not permitted for this app in the simulator")

    def _h_people_get(self, call: SimCall, pid: str) -> httpx.Response:
        em = self.email_for_user_id(pid)
        if em is None:
            return google_error(404, "Requested entity was not found.")
        return httpx.Response(200, json={"resourceName": f"people/{pid}", "emailAddresses": [
            {"metadata": {"primary": True}, "value": em}]})

    def _h_admin_user(self, call: SimCall, uk: str) -> httpx.Response:
        em = uk if "@" in uk else self.email_for_user_id(uk)
        if em is None:
            return google_error(404, "Resource Not Found: userKey", reason="notFound")
        return httpx.Response(200, json={"kind": "admin#directory#user",
                                         "id": self.user_id(em), "primaryEmail": em,
                                         "suspended": False, "isAdmin": False})


SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/meetings.space.readonly",
    "https://www.googleapis.com/auth/documents.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]


def _display(email_: str) -> str:
    local = email_.split("@")[0]
    return " ".join(p.capitalize() for p in re.split(r"[._-]", local) if p)


def _paged(call: SimCall, key: str, items: list[dict[str, Any]], default: int, maximum: int,
           *, total: bool = False) -> httpx.Response:
    p = {k: v[-1] for k, v in call.params.items()}
    size = int(p.get("pageSize", default) or default)
    size = default if size <= 0 else min(size, maximum)
    tok = p.get("pageToken", "")
    offset = int(tok.removeprefix("simpg-")) if tok.startswith("simpg-") else 0
    if tok and not tok.startswith("simpg-"):
        return google_error(400, "Invalid page token")
    body: dict[str, Any] = {}
    page = items[offset:offset + size]
    if page:
        body[key] = page
    if offset + size < len(items):
        body["nextPageToken"] = f"simpg-{offset + size}"
    if total:
        body["totalSize"] = len(items)
    return httpx.Response(200, json=body)


_COND = re.compile(
    r'^\s*(space\.name|space\.meeting_code|start_time|end_time)\s*'
    r'(>=|<=|=|>|<|IS NULL|IS NOT NULL)\s*("([^"]*)")?\s*$', re.IGNORECASE)


def _conf_filter(expr: str) -> Callable[[SimConference], bool]:
    parts = re.split(r"\s+AND\s+", expr.strip(), flags=re.IGNORECASE)
    preds: list[Callable[[SimConference], bool]] = []
    for part in parts:
        part = part.strip().strip("()")
        m = _COND.match(part)
        if not m:
            raise ValueError(part)
        fld, op, val = m.group(1).lower(), m.group(2).upper(), m.group(4)

        def pred(c: SimConference, fld: str = fld, op: str = op, val: str | None = val) -> bool:
            if fld == "space.name":
                return op == "=" and c.space.name == val
            if fld == "space.meeting_code":
                return op == "=" and c.space.meeting_code == val
            actual = c.start if fld == "start_time" else c.end
            if op == "IS NULL":
                return actual is None
            if op == "IS NOT NULL":
                return actual is not None
            if actual is None or val is None:
                return False
            ref = parse_ts(val)
            return {"=": actual == ref, ">=": actual >= ref, "<=": actual <= ref,
                    ">": actual > ref, "<": actual < ref}[op]

        preds.append(pred)
    return lambda c: all(p(c) for p in preds)
