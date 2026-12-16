"""Parse Google Workspace Events (Meet) CloudEvents into ``ParsedMeetEvent``.

Payload shape (includeResource=false), per "Subscribe to Google Meet events":

* ``google.workspace.meet.conference.v2.started|ended`` ->
  ``{"conferenceRecord": {"name": "conferenceRecords/C"}}``
* ``google.workspace.meet.transcript.v2.started|ended|fileGenerated`` ->
  ``{"transcript": {"name": "conferenceRecords/C/transcripts/T"}}``

``ce-subject`` is the Meet space (``//meet.googleapis.com/spaces/S``). Unknown/unsupported
types (incl. subscription lifecycle events) map to ``kind="OTHER"``; the parser never raises.
"""

from __future__ import annotations

from typing import Any

from app.domain.models import ParsedMeetEvent, WorkspaceEvent

CONFERENCE_STARTED = "CONFERENCE_STARTED"
CONFERENCE_ENDED = "CONFERENCE_ENDED"
TRANSCRIPT_FILE_GENERATED = "TRANSCRIPT_FILE_GENERATED"
OTHER = "OTHER"

EVENT_TYPE_CONFERENCE_STARTED = "google.workspace.meet.conference.v2.started"
EVENT_TYPE_CONFERENCE_ENDED = "google.workspace.meet.conference.v2.ended"
EVENT_TYPE_TRANSCRIPT_FILE_GENERATED = "google.workspace.meet.transcript.v2.fileGenerated"

_KINDS = {
    EVENT_TYPE_CONFERENCE_STARTED: CONFERENCE_STARTED,
    EVENT_TYPE_CONFERENCE_ENDED: CONFERENCE_ENDED,
    EVENT_TYPE_TRANSCRIPT_FILE_GENERATED: TRANSCRIPT_FILE_GENERATED,
}
_MEET_PREFIX = "//meet.googleapis.com/"


def _name(payload: dict[str, Any], key: str) -> str | None:
    obj = payload.get(key)
    if isinstance(obj, dict) and isinstance(obj.get("name"), str) and obj["name"]:
        return str(obj["name"])
    return None


def _space_from_subject(subject: str | None) -> str | None:
    if not subject or not subject.startswith(_MEET_PREFIX):
        return None
    rest = subject[len(_MEET_PREFIX):]
    if rest.startswith("spaces/") and len(rest) > len("spaces/") and "/" not in rest[7:]:
        return rest
    return None


def _conference_prefix(resource_name: str | None) -> str | None:
    if not resource_name or not resource_name.startswith("conferenceRecords/"):
        return None
    parts = resource_name.split("/")
    if len(parts) < 2 or not parts[1]:
        return None
    return f"conferenceRecords/{parts[1]}"


def parse_workspace_event(event: WorkspaceEvent) -> ParsedMeetEvent:
    kind = _KINDS.get(event.event_type, OTHER)
    payload = event.payload if isinstance(event.payload, dict) else {}
    conference: str | None = None
    transcript: str | None = None
    if kind in (CONFERENCE_STARTED, CONFERENCE_ENDED):
        conference = _conference_prefix(_name(payload, "conferenceRecord"))
        if conference is None:
            kind = OTHER
    elif kind == TRANSCRIPT_FILE_GENERATED:
        raw = _name(payload, "transcript")
        conference = _conference_prefix(raw)
        if raw is None or conference is None or "/transcripts/" not in raw:
            kind = OTHER
            conference = None
        else:
            transcript = raw
    return ParsedMeetEvent(
        kind=kind,
        event_id=event.event_id,
        space_name=_space_from_subject(event.subject),
        conference_record_name=conference,
        transcript_name=transcript,
        occurred_at=event.time,
    )
