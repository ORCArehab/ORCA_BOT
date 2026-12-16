from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx

from app.core.exceptions import AuthorizationError
from app.domain.enums import TranscriptSourceKind
from app.domain.models import WorkspaceEvent
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_meet.client import MEET_BASE, GoogleMeetClient
from app.integrations.google_meet.events import parse_workspace_event

CONF = "conferenceRecords/conf-1"
TR = f"{CONF}/transcripts/tr-1"


@respx.mock
async def test_resolve_space_by_meeting_code(api: GoogleApiClient) -> None:
    respx.get(f"{MEET_BASE}/spaces/abc-mnop-xyz").mock(return_value=httpx.Response(
        200, json={"name": "spaces/jQCFfuBOdN5z", "meetingCode": "abc-mnop-xyz"}))
    respx.get(f"{MEET_BASE}/spaces/zzz-zzzz-zzz").mock(return_value=httpx.Response(404))
    meet = GoogleMeetClient(api)
    assert await meet.resolve_space("ABC-mnop-xyz") == "spaces/jQCFfuBOdN5z"
    assert await meet.resolve_space("zzz-zzzz-zzz") is None
    assert await meet.resolve_space("not a code") is None
    assert await meet.resolve_space("spaces/already") == "spaces/already"


@respx.mock
async def test_list_conference_records_filter_and_pagination(api: GoogleApiClient) -> None:
    route = respx.get(f"{MEET_BASE}/conferenceRecords").mock(side_effect=[
        httpx.Response(200, json={"conferenceRecords": [
            {"name": "conferenceRecords/c2", "space": "spaces/S",
             "startTime": "2026-12-15T17:02:00Z", "endTime": "2026-12-15T17:31:00Z"}],
            "nextPageToken": "n"}),
        httpx.Response(200, json={"conferenceRecords": [
            {"name": "conferenceRecords/c1", "space": "spaces/S",
             "startTime": "2026-12-08T17:00:00.5Z"},
            {"name": "conferenceRecords/bad", "space": "spaces/S"}]}),
    ])
    recs = await GoogleMeetClient(api).list_conference_records(
        "spaces/S", start_after=datetime(2026, 12, 1, tzinfo=UTC),
        start_before=datetime(2026, 12, 31, tzinfo=UTC))
    assert [r.name for r in recs] == ["conferenceRecords/c2", "conferenceRecords/c1"]
    assert recs[0].end_time == datetime(2026, 12, 15, 17, 31, tzinfo=UTC)
    flt = route.calls[0].request.url.params["filter"]
    assert flt == ('space.name="spaces/S" AND start_time>="2026-12-01T00:00:00.000Z" '
                   'AND start_time<="2026-12-31T00:00:00.000Z"')
    assert route.calls[0].request.url.params["pageSize"] == "100"
    assert route.calls[1].request.url.params["pageToken"] == "n"


async def test_rejects_filter_injection(api: GoogleApiClient) -> None:
    with pytest.raises(ValueError, match="space name"):
        await GoogleMeetClient(api).list_conference_records('spaces/S" OR space.name="x')


@respx.mock
async def test_get_conference_record_404(api: GoogleApiClient) -> None:
    respx.get(f"{MEET_BASE}/{CONF}").mock(return_value=httpx.Response(404))
    assert await GoogleMeetClient(api).get_conference_record(CONF) is None


@respx.mock
async def test_list_transcripts(api: GoogleApiClient) -> None:
    respx.get(f"{MEET_BASE}/{CONF}/transcripts").mock(return_value=httpx.Response(200, json={
        "transcripts": [{"name": TR, "state": "FILE_GENERATED",
                         "startTime": "2026-12-15T17:03:00Z", "endTime": "2026-12-15T17:30:00Z",
                         "docsDestination": {"document": "1AbCdEfGhIjK",
                                             "exportUri": "https://docs.google.com/d/1AbC"}}]}))
    refs = await GoogleMeetClient(api).list_transcripts(CONF)
    assert len(refs) == 1
    ref = refs[0]
    assert ref.source == TranscriptSourceKind.MEET_API
    assert ref.transcript_name == TR
    assert ref.conference_record_name == CONF
    assert ref.docs_document_id == "1AbCdEfGhIjK"
    assert ref.state == "FILE_GENERATED"


@respx.mock
async def test_list_entries_paginates_and_resolves_speakers(api: GoogleApiClient) -> None:
    p_alex = f"{CONF}/participants/p1"
    p_anon = f"{CONF}/participants/p2"
    p_gone = f"{CONF}/participants/p3"
    entries = respx.get(f"{MEET_BASE}/{TR}/entries").mock(side_effect=[
        httpx.Response(200, json={"transcriptEntries": [
            {"name": f"{TR}/entries/1", "participant": p_alex, "text": " Hello team. ",
             "languageCode": "en-US", "startTime": "2026-12-15T17:03:01Z",
             "endTime": "2026-12-15T17:03:04Z"},
            {"name": f"{TR}/entries/2", "participant": p_anon, "text": "Hi."}],
            "nextPageToken": "pg2"}),
        httpx.Response(200, json={"transcriptEntries": [
            {"name": f"{TR}/entries/3", "participant": p_alex, "text": "Agenda first."},
            {"name": f"{TR}/entries/4", "participant": p_gone, "text": "Dial-in here."},
            {"name": f"{TR}/entries/5", "participant": p_alex, "text": "   "}]}),
    ])
    alex = respx.get(f"{MEET_BASE}/{p_alex}").mock(return_value=httpx.Response(
        200, json={"name": p_alex, "signedinUser": {"user": "users/1",
                                                     "displayName": "Alex Rivera"}}))
    respx.get(f"{MEET_BASE}/{p_anon}").mock(return_value=httpx.Response(
        200, json={"name": p_anon, "anonymousUser": {"displayName": "Guest Visitor"}}))
    respx.get(f"{MEET_BASE}/{p_gone}").mock(return_value=httpx.Response(403))
    segs = await GoogleMeetClient(api).list_transcript_entries(TR)
    assert [s.ref for s in segs] == ["T0001", "T0002", "T0003", "T0004"]
    assert [s.speaker for s in segs] == ["Alex Rivera", "Guest Visitor", "Alex Rivera", None]
    assert segs[0].text == "Hello team."
    assert segs[0].start_time == datetime(2026, 12, 15, 17, 3, 1, tzinfo=UTC)
    assert alex.call_count == 1  # cached per call
    assert entries.calls[1].request.url.params["pageToken"] == "pg2"


@respx.mock
async def test_entries_403_propagates_as_authorization_error(api: GoogleApiClient) -> None:
    respx.get(f"{MEET_BASE}/{TR}/entries").mock(return_value=httpx.Response(403))
    with pytest.raises(AuthorizationError):
        await GoogleMeetClient(api).list_transcript_entries(TR)


# ------------------------------------------------------------------ event parser
def _ev(event_type: str, payload: dict[str, object], subject: str | None = None
        ) -> WorkspaceEvent:
    return WorkspaceEvent(event_id="ce-1", event_type=event_type,
                          subject=subject or "//meet.googleapis.com/spaces/S1",
                          time=datetime(2026, 12, 15, 17, 2, tzinfo=UTC), payload=payload)


def test_parse_conference_started() -> None:
    p = parse_workspace_event(_ev("google.workspace.meet.conference.v2.started",
                                  {"conferenceRecord": {"name": "conferenceRecords/c9"}}))
    assert p.kind == "CONFERENCE_STARTED"
    assert p.space_name == "spaces/S1"
    assert p.conference_record_name == "conferenceRecords/c9"
    assert p.transcript_name is None
    assert p.occurred_at == datetime(2026, 12, 15, 17, 2, tzinfo=UTC)


def test_parse_transcript_file_generated() -> None:
    p = parse_workspace_event(_ev("google.workspace.meet.transcript.v2.fileGenerated",
                                  {"transcript": {"name": "conferenceRecords/c9/transcripts/t1"}}))
    assert p.kind == "TRANSCRIPT_FILE_GENERATED"
    assert p.conference_record_name == "conferenceRecords/c9"
    assert p.transcript_name == "conferenceRecords/c9/transcripts/t1"


def test_parse_conference_ended() -> None:
    p = parse_workspace_event(_ev("google.workspace.meet.conference.v2.ended",
                                  {"conferenceRecord": {"name": "conferenceRecords/c9"}}))
    assert p.kind == "CONFERENCE_ENDED"


@pytest.mark.parametrize(("etype", "payload", "subject"), [
    ("google.workspace.events.subscription.v1.expirationReminder", {"subscription": {}}, None),
    ("google.workspace.meet.conference.v2.started", {}, None),
    ("google.workspace.meet.conference.v2.started", {"conferenceRecord": "x"}, None),
    ("google.workspace.meet.transcript.v2.fileGenerated",
     {"transcript": {"name": "conferenceRecords/c9"}}, None),
    ("google.workspace.meet.transcript.v2.fileGenerated", {"transcript": {"name": "bad"}},
     "//chat.googleapis.com/spaces/X"),
    ("totally.unknown", {"weird": [1, 2]}, ""),
])
def test_parse_robust_to_unknown_and_malformed(etype: str, payload: dict[str, object],
                                               subject: str | None) -> None:
    ev = WorkspaceEvent(event_id="ce-x", event_type=etype, subject=subject, payload=payload)
    p = parse_workspace_event(ev)
    assert p.kind == "OTHER"
    assert p.event_id == "ce-x"
    assert p.transcript_name is None
