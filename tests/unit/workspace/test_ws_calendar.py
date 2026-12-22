from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from app.core.clock import FrozenClock
from app.core.exceptions import ModeViolation
from app.domain.enums import AttendeeResponse, OperatingMode
from app.domain.modes import capabilities_for
from app.integrations.google_calendar.client import (
    CALENDAR_BASE,
    BotAttendeeMissing,
    GoogleCalendarClient,
)
from app.integrations.google_calendar.normalize import normalize_event
from app.integrations.google_common.client import GoogleApiClient

BOT = "orcabot@orcarehab.com"
EVENTS = f"{CALENDAR_BASE}/calendars/primary/events"


def raw_event(event_id: str = "evt1", **over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "id": event_id,
        "etag": '"3181161784712000"',
        "status": "confirmed",
        "iCalUID": f"{event_id}@google.com",
        "summary": "Synthetic weekly sync",
        "updated": "2026-12-10T10:00:00.000Z",
        "sequence": 2,
        "organizer": {"email": "Alex.Rivera@orcarehab.com"},
        "creator": {"email": "alex.rivera@orcarehab.com"},
        "start": {"dateTime": "2026-12-15T09:00:00-08:00", "timeZone": "America/Los_Angeles"},
        "end": {"dateTime": "2026-12-15T09:30:00-08:00"},
        "attendees": [
            {"email": "alex.rivera@orcarehab.com", "organizer": True,
             "responseStatus": "accepted"},
            {"email": "jamie.chen@orcarehab.com", "responseStatus": "tentative",
             "comment": "maybe", "additionalGuests": 1},
            {"email": "partner@example.com", "responseStatus": "needsAction", "optional": True},
            {"email": BOT, "self": True, "responseStatus": "needsAction"},
            {"email": "room-1@resource.calendar.google.com", "resource": True,
             "responseStatus": "accepted"},
        ],
        "conferenceData": {
            "conferenceId": "abc-mnop-xyz",
            "conferenceSolution": {"key": {"type": "hangoutsMeet"}},
            "entryPoints": [
                {"entryPointType": "video", "uri": "https://meet.google.com/abc-mnop-xyz",
                 "meetingCode": "abc-mnop-xyz"},
                {"entryPointType": "phone", "uri": "tel:+1-555-0100"},
            ],
        },
        "attachments": [{"fileId": "doc123", "title": "Notes - Transcript",
                         "mimeType": "application/vnd.google-apps.document",
                         "fileUrl": "https://docs.google.com/document/d/doc123/edit"}],
        "extendedProperties": {"private": {"orca_synthetic": "true"}},
    }
    ev.update(over)
    return ev


def make_client(api: GoogleApiClient, clock: FrozenClock,
                mode: OperatingMode | None = None) -> GoogleCalendarClient:
    caps = capabilities_for(mode) if mode else None
    return GoogleCalendarClient(api, bot_email=BOT, clock=clock, capabilities=caps)


# ------------------------------------------------------------------ normalization
def test_normalize_full_event() -> None:
    ev = normalize_event(raw_event(), bot_email=BOT)
    assert ev.event_id == "evt1"
    assert ev.organizer_email == "alex.rivera@orcarehab.com"
    assert ev.start == datetime(2026, 12, 15, 17, 0, tzinfo=UTC)
    assert ev.meeting_code == "abc-mnop-xyz"
    assert ev.meet_uri == "https://meet.google.com/abc-mnop-xyz"
    assert ev.conference_id == "abc-mnop-xyz"
    assert ev.is_synthetic
    assert ev.sequence == 2
    assert ev.bot_response == AttendeeResponse.NEEDS_ACTION
    assert [a.email for a in ev.attendees if a.organizer] == ["alex.rivera@orcarehab.com"]
    assert any(a.resource for a in ev.attendees)
    assert any(a.optional for a in ev.attendees)
    assert ev.attachments[0].file_id == "doc123"


def test_normalize_recurring_instance_and_all_day() -> None:
    ev = normalize_event(raw_event(
        "series1_20261215T170000Z", recurringEventId="series1",
        originalStartTime={"dateTime": "2026-12-15T17:00:00Z"},
        start={"date": "2026-12-15"}, end={"date": "2026-12-16"}), bot_email=BOT)
    assert ev.recurring_event_id == "series1"
    assert ev.original_start_time == datetime(2026, 12, 15, 17, tzinfo=UTC)
    assert ev.start == datetime(2026, 12, 15, tzinfo=UTC)


def test_normalize_non_meet_and_hangout_link_and_tombstone() -> None:
    zoom = raw_event(conferenceData={"conferenceSolution": {"key": {"type": "addOn"}},
                                     "entryPoints": [{"entryPointType": "video",
                                                      "uri": "https://zoom.example.com/j/1"}]})
    assert normalize_event(zoom).meeting_code is None
    legacy = raw_event(hangoutLink="https://meet.google.com/qrs-tuvw-xyz")
    legacy.pop("conferenceData")
    assert normalize_event(legacy).meeting_code == "qrs-tuvw-xyz"
    tomb = normalize_event({"id": "gone1", "status": "cancelled"})
    assert tomb.status == "cancelled"
    assert tomb.ical_uid == "gone1"
    assert not tomb.is_synthetic


@pytest.mark.parametrize(("ext", "expected"), [
    # Organizer-set marker: shared properties are copied to the bot's calendar copy.
    ({"shared": {"orca_synthetic": "true"}}, True),
    ({"shared": {"orca_synthetic": " TRUE "}}, True),
    ({"private": {"orca_synthetic": "true"}}, True),
    ({"shared": {"orca_synthetic": "false"}, "private": {"orca_synthetic": "true"}}, True),
    ({"shared": {"orca_synthetic": "false"}}, False),
    ({"shared": {"orca_synthetic": "yes"}}, False),
    ({"shared": {"other": "true"}}, False),
    ({"shared": "true"}, False),
    ({}, False),
])
def test_synthetic_marker_shared_or_private(ext: dict[str, Any], expected: bool) -> None:
    assert normalize_event(raw_event(extendedProperties=ext), bot_email=BOT).is_synthetic is (
        expected)


def test_synthetic_marker_absent() -> None:
    raw = raw_event()
    raw.pop("extendedProperties")
    assert not normalize_event(raw, bot_email=BOT).is_synthetic


def test_bot_detected_by_email_without_self_flag() -> None:
    raw = raw_event()
    raw["attendees"][3].pop("self")
    assert normalize_event(raw, bot_email=BOT).bot_response == AttendeeResponse.NEEDS_ACTION


# ------------------------------------------------------------------ sync
@respx.mock
async def test_incremental_sync_paginates(api: GoogleApiClient, clock: FrozenClock) -> None:
    route = respx.get(EVENTS).mock(side_effect=[
        httpx.Response(200, json={"items": [raw_event("e1")], "nextPageToken": "p2"}),
        httpx.Response(200, json={"items": [raw_event("e2"),
                                            {"id": "e3", "status": "cancelled"}],
                                  "nextSyncToken": "sync-2"}),
    ])
    res = await make_client(api, clock).sync("sync-1")
    assert [e.event_id for e in res.events] == ["e1", "e2", "e3"]
    assert res.next_sync_token == "sync-2"
    assert not res.full_sync_performed
    p1 = route.calls[0].request.url.params
    assert p1["syncToken"] == "sync-1"
    assert p1["singleEvents"] == "true"
    assert "timeMin" not in p1
    assert route.calls[1].request.url.params["pageToken"] == "p2"


@respx.mock
async def test_full_sync_uses_time_min(api: GoogleApiClient, clock: FrozenClock) -> None:
    route = respx.get(EVENTS).mock(return_value=httpx.Response(
        200, json={"items": [], "nextSyncToken": "s1"}))
    res = await make_client(api, clock).sync(None)
    assert res.full_sync_performed
    params = route.calls.last.request.url.params
    assert params["timeMin"] == "2026-12-07T17:00:00.000Z"
    assert "syncToken" not in params


@respx.mock
async def test_410_gone_triggers_full_resync(api: GoogleApiClient, clock: FrozenClock) -> None:
    route = respx.get(EVENTS).mock(side_effect=[
        httpx.Response(410, json={"error": {"code": 410, "errors": [
            {"reason": "fullSyncRequired"}]}}),
        httpx.Response(200, json={"items": [raw_event("e9")], "nextSyncToken": "fresh"}),
    ])
    res = await make_client(api, clock).sync("stale")
    assert res.full_sync_performed
    assert res.next_sync_token == "fresh"
    assert [e.event_id for e in res.events] == ["e9"]
    assert "syncToken" not in route.calls[1].request.url.params


@respx.mock
async def test_get_event_404_is_none(api: GoogleApiClient, clock: FrozenClock) -> None:
    respx.get(f"{EVENTS}/missing").mock(return_value=httpx.Response(404))
    assert await make_client(api, clock).get_event("missing") is None


# ------------------------------------------------------------------ respond
@respx.mock
async def test_respond_patches_only_bot_status(api: GoogleApiClient, clock: FrozenClock
                                               ) -> None:
    original = raw_event()
    respx.get(f"{EVENTS}/evt1").mock(return_value=httpx.Response(200, json=original))
    patch = respx.patch(f"{EVENTS}/evt1").mock(return_value=httpx.Response(200, json={}))
    await make_client(api, clock, OperatingMode.PILOT).respond("evt1",
                                                               AttendeeResponse.ACCEPTED)
    req = patch.calls.last.request
    assert req.url.params["sendUpdates"] == "none"
    assert req.headers["If-Match"] == original["etag"]
    body = json.loads(req.content)
    assert set(body) == {"attendees"}
    sent = body["attendees"]
    for before, after in zip(original["attendees"], sent, strict=True):
        if before.get("self"):
            assert after == {**before, "responseStatus": "accepted"}
        else:
            assert after == before  # every other attendee untouched (incl. extra fields)


@respx.mock
async def test_respond_noop_when_already_set(api: GoogleApiClient, clock: FrozenClock) -> None:
    raw = raw_event()
    raw["attendees"][3]["responseStatus"] = "accepted"
    respx.get(f"{EVENTS}/evt1").mock(return_value=httpx.Response(200, json=raw))
    patch = respx.patch(f"{EVENTS}/evt1")
    await make_client(api, clock).respond("evt1", AttendeeResponse.ACCEPTED)
    assert patch.call_count == 0


@respx.mock
async def test_respond_retries_once_on_412(api: GoogleApiClient, clock: FrozenClock) -> None:
    get = respx.get(f"{EVENTS}/evt1").mock(return_value=httpx.Response(200, json=raw_event()))
    respx.patch(f"{EVENTS}/evt1").mock(side_effect=[httpx.Response(412),
                                                    httpx.Response(200, json={})])
    await make_client(api, clock).respond("evt1", AttendeeResponse.DECLINED)
    assert get.call_count == 2


@respx.mock
async def test_respond_bot_not_attendee(api: GoogleApiClient, clock: FrozenClock) -> None:
    raw = raw_event()
    raw["attendees"] = raw["attendees"][:2]
    respx.get(f"{EVENTS}/evt1").mock(return_value=httpx.Response(200, json=raw))
    with pytest.raises(BotAttendeeMissing):
        await make_client(api, clock).respond("evt1", AttendeeResponse.ACCEPTED)


@pytest.mark.parametrize("mode", [OperatingMode.READ_ONLY, OperatingMode.PREVIEW])
@respx.mock
async def test_mutations_blocked_by_mode(api: GoogleApiClient, clock: FrozenClock,
                                         mode: OperatingMode) -> None:
    client = make_client(api, clock, mode)
    with pytest.raises(ModeViolation):
        await client.respond("evt1", AttendeeResponse.ACCEPTED)
    with pytest.raises(ModeViolation):
        await client.watch("ch1", "tok", "https://orca.example.com/webhooks/calendar", 3600)
    assert len(respx.calls) == 0


# ------------------------------------------------------------------ channels
@respx.mock
async def test_watch_and_stop(api: GoogleApiClient, clock: FrozenClock) -> None:
    watch = respx.post(f"{EVENTS}/watch").mock(return_value=httpx.Response(200, json={
        "kind": "api#channel", "id": "ch1", "resourceId": "res-9",
        "expiration": "1766000000000"}))
    ch = await make_client(api, clock, OperatingMode.PRODUCTION).watch(
        "ch1", "chan-token", "https://orca.example.com/webhooks/calendar", 86400)
    body = json.loads(watch.calls.last.request.content)
    assert body == {"id": "ch1", "type": "web_hook",
                    "address": "https://orca.example.com/webhooks/calendar",
                    "token": "chan-token", "params": {"ttl": "86400"}}
    assert ch.resource_id == "res-9"
    assert ch.expiration == datetime.fromtimestamp(1766000000, tz=UTC)

    stop = respx.post(f"{CALENDAR_BASE}/channels/stop").mock(
        side_effect=[httpx.Response(204), httpx.Response(404)])
    client = make_client(api, clock)
    await client.stop_channel("ch1", "res-9")
    await client.stop_channel("ch1", "res-9")  # already stopped -> no error
    assert json.loads(stop.calls[0].request.content) == {"id": "ch1", "resourceId": "res-9"}


async def test_watch_requires_https(api: GoogleApiClient, clock: FrozenClock) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        await make_client(api, clock).watch("c", "t", "http://insecure", 60)
