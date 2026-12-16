"""Google Meet REST API v2 adapter (read-only; scope ``meetings.space.readonly``).

Endpoints (https://developers.google.com/workspace/meet/api/reference/rest/v2):

* ``GET /v2/spaces/{space|meetingCode}``
* ``GET /v2/conferenceRecords?filter=space.name="spaces/X" AND start_time>=... AND ...``
* ``GET /v2/conferenceRecords/{c}``
* ``GET /v2/conferenceRecords/{c}/transcripts``
* ``GET /v2/conferenceRecords/{c}/transcripts/{t}/entries`` (pageSize <= 100)
* ``GET /v2/conferenceRecords/{c}/participants/{p}``

Transcript entry text is passed through to the caller but never logged.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

from app.core.exceptions import AuthorizationError
from app.domain.enums import TranscriptSourceKind
from app.domain.models import ConferenceRecord, TranscriptRef, TranscriptSegment
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_common.errors import GoogleBadRequest, GoogleNotFound
from app.integrations.google_common.timeutil import format_rfc3339, parse_rfc3339

logger = logging.getLogger(__name__)

MEET_BASE = "https://meet.googleapis.com/v2"
MAX_PAGES = 500
_SPACE_RE = re.compile(r"^spaces/[A-Za-z0-9_-]+$")
_CODE_RE = re.compile(r"^[a-z]{3}-?[a-z]{4}-?[a-z]{3}$")
_CONF_RE = re.compile(r"^conferenceRecords/[A-Za-z0-9_-]+$")
_TRANSCRIPT_RE = re.compile(r"^conferenceRecords/[A-Za-z0-9_-]+/transcripts/[A-Za-z0-9_-]+$")


def segment_ref(index: int) -> str:
    """Stable citation id: 1 -> ``T0001``."""
    return f"T{index:04d}"


def _check(pattern: re.Pattern[str], value: str, what: str) -> None:
    if not pattern.match(value):
        raise ValueError(f"invalid {what}")


def conference_record_from_json(raw: dict[str, Any]) -> ConferenceRecord | None:
    start = parse_rfc3339(raw.get("startTime"))
    name = raw.get("name")
    space = raw.get("space")
    if not isinstance(name, str) or start is None or not isinstance(space, str):
        return None
    return ConferenceRecord(name=name, space_name=space, start_time=start,
                            end_time=parse_rfc3339(raw.get("endTime")))


def transcript_ref_from_json(conference_record_name: str, raw: dict[str, Any],
                             source: TranscriptSourceKind = TranscriptSourceKind.MEET_API,
                             ) -> TranscriptRef | None:
    name = raw.get("name")
    if not isinstance(name, str):
        return None
    docs_raw = raw.get("docsDestination")
    docs: dict[str, Any] = docs_raw if isinstance(docs_raw, dict) else {}
    return TranscriptRef(
        source=source,
        conference_record_name=conference_record_name,
        transcript_name=name,
        docs_document_id=docs.get("document") or None,
        export_uri=docs.get("exportUri") or None,
        state=raw.get("state") or None,
        start_time=parse_rfc3339(raw.get("startTime")),
        end_time=parse_rfc3339(raw.get("endTime")),
    )


def participant_display_name(raw: dict[str, Any]) -> str | None:
    for key in ("signedinUser", "anonymousUser", "phoneUser"):
        user = raw.get(key)
        if isinstance(user, dict) and isinstance(user.get("displayName"), str):
            return str(user["displayName"]) or None
    return None


class GoogleMeetClient:
    """``MeetClient`` implementation."""

    def __init__(self, api: GoogleApiClient, *, page_size: int = 100) -> None:
        self._api = api
        self._page_size = min(page_size, 100)

    async def _paginate(self, url: str, key: str, params: dict[str, Any] | None = None
                        ) -> AsyncIterator[dict[str, Any]]:
        page_token: str | None = None
        for _ in range(MAX_PAGES):
            q: dict[str, Any] = {"pageSize": str(self._page_size), **(params or {})}
            if page_token:
                q["pageToken"] = page_token
            body = await self._api.get_json(url, params=q)
            for item in body.get(key) or []:
                if isinstance(item, dict):
                    yield item
            page_token = body.get("nextPageToken") or None
            if not page_token:
                return
        logger.error("meet_pagination_limit_reached", extra={"key": key})

    # ------------------------------------------------------------------ spaces
    async def resolve_space(self, meeting_code: str) -> str | None:
        code = meeting_code.strip().lower()
        if _SPACE_RE.match(meeting_code):
            return meeting_code
        if not _CODE_RE.match(code):
            return None
        try:
            body = await self._api.get_json(f"{MEET_BASE}/spaces/{code}")
        except (GoogleNotFound, GoogleBadRequest):
            return None
        name = body.get("name")
        return name if isinstance(name, str) and name else None

    # ------------------------------------------------------------------ conference records
    async def list_conference_records(
        self, space_name: str, *, start_after: datetime | None = None,
        start_before: datetime | None = None,
    ) -> Sequence[ConferenceRecord]:
        _check(_SPACE_RE, space_name, "space name")
        clauses = [f'space.name="{space_name}"']
        if start_after is not None:
            clauses.append(f'start_time>="{format_rfc3339(start_after)}"')
        if start_before is not None:
            clauses.append(f'start_time<="{format_rfc3339(start_before)}"')
        records: list[ConferenceRecord] = []
        async for item in self._paginate(f"{MEET_BASE}/conferenceRecords", "conferenceRecords",
                                         {"filter": " AND ".join(clauses)}):
            rec = conference_record_from_json(item)
            if rec is not None:
                records.append(rec)
        return records

    async def get_conference_record(self, name: str) -> ConferenceRecord | None:
        _check(_CONF_RE, name, "conference record name")
        try:
            body = await self._api.get_json(f"{MEET_BASE}/{name}")
        except GoogleNotFound:
            return None
        return conference_record_from_json(body)

    # ------------------------------------------------------------------ transcripts
    async def list_transcripts(self, conference_record_name: str) -> Sequence[TranscriptRef]:
        _check(_CONF_RE, conference_record_name, "conference record name")
        refs: list[TranscriptRef] = []
        async for item in self._paginate(f"{MEET_BASE}/{conference_record_name}/transcripts",
                                         "transcripts"):
            ref = transcript_ref_from_json(conference_record_name, item)
            if ref is not None:
                refs.append(ref)
        return refs

    async def list_transcript_entries(self, transcript_name: str
                                      ) -> Sequence[TranscriptSegment]:
        _check(_TRANSCRIPT_RE, transcript_name, "transcript name")
        speakers: dict[str, str | None] = {}  # participant cache, per call only
        segments: list[TranscriptSegment] = []
        async for item in self._paginate(f"{MEET_BASE}/{transcript_name}/entries",
                                         "transcriptEntries"):
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            participant = item.get("participant")
            speaker: str | None = None
            if isinstance(participant, str) and participant:
                if participant not in speakers:
                    speakers[participant] = await self._participant_name(participant)
                speaker = speakers[participant]
            segments.append(TranscriptSegment(
                ref=segment_ref(len(segments) + 1),
                speaker=speaker,
                text=text.strip(),
                start_time=parse_rfc3339(item.get("startTime")),
                end_time=parse_rfc3339(item.get("endTime")),
            ))
        logger.info("meet_transcript_entries_listed", extra={"segment_count": len(segments)})
        return segments

    async def _participant_name(self, participant_name: str) -> str | None:
        if not participant_name.startswith("conferenceRecords/"):
            return None
        try:
            body = await self._api.get_json(f"{MEET_BASE}/{participant_name}")
        except (GoogleNotFound, AuthorizationError):
            return None
        return participant_display_name(body)
