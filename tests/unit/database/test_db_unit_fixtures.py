"""Synthetic fixture sanity checks: coverage of scenarios and NO real-looking data."""

from __future__ import annotations

import json
import re

from tests.fixtures.synthetic import (
    BOT_EMAIL,
    EVENT_KEYS,
    FIXTURE_DIR,
    events_without_transcript,
    load_calendar_events,
    load_conference_records,
    load_external_emails,
    load_people,
    load_transcript_refs,
    synthetic_transcript,
)


def test_all_scenarios_present():
    events = load_calendar_events()
    assert set(EVENT_KEYS) == set(events)
    rec = [events[k] for k in ("recurring_1", "recurring_2", "recurring_3")]
    assert len({e.event_id for e in rec}) == 3
    assert len({e.meet_space_name for e in rec}) == 1
    assert len({e.ical_uid for e in rec}) == 1
    assert events["cancelled"].status == "cancelled"
    assert events["rescheduled_after"].sequence > events["rescheduled_before"].sequence
    assert events["rescheduled_after"].event_id == events["rescheduled_before"].event_id
    assert events["external_organizer"].organizer_email.endswith("@example.com")
    assert any(a.email.endswith("@example.com") for a in events["external_participant"].attendees)
    assert "HR" in events["hr_sensitive"].summary
    assert all(e.is_synthetic for e in events.values())
    assert all(e.bot_response is not None for e in events.values())
    assert all(any(a.email == BOT_EMAIL for a in e.attendees) for e in events.values())


def test_conference_records_fall_inside_their_instance_window():
    events = load_calendar_events()
    for key, cr in load_conference_records().items():
        ev = events[key]
        assert ev.meet_space_name == cr.space_name
        assert abs((cr.start_time - ev.start).total_seconds()) <= 30 * 60


def test_people_and_transcripts():
    people = load_people()
    assert all(p.email.endswith("@orcarehab.com") for p in people)
    assert any(not p.active for p in people)
    assert all(e.endswith("@example.com") for e in load_external_emails())
    refs = load_transcript_refs()
    assert set(events_without_transcript()).isdisjoint(refs)
    t = synthetic_transcript(refs["single"])
    assert t.segments[0].ref == "T0001"
    assert t.segments[1].start_time is not None


def test_only_synthetic_domains_in_fixture_files():
    allowed = {"orcarehab.com", "example.com", "resource.calendar.google.com", "google.com"}
    for path in FIXTURE_DIR.glob("*.json"):
        text = path.read_text()
        json.loads(text)
        for domain in re.findall(r"[\w.+-]+@([\w.-]+)", text):
            assert domain in allowed, (path.name, domain)
