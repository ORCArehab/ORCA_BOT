"""Synthetic fixtures (Agent 3): calendar events, conference/transcript metadata, people.

Everything here is FICTIONAL: ``@orcarehab.com`` people are made-up names, externals use
``@example.com``; no real employees, patients, or meeting content.

Usage::

    from tests.fixtures.synthetic import load_calendar_events, synthetic_transcript
    events = load_calendar_events()
    events["recurring_2"].meet_space_name  # "spaces/SYNTHOPS0001" (shared by 3 instances)
"""

from __future__ import annotations

import json
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import Any

from app.domain.enums import TranscriptSourceKind
from app.domain.models import (
    CalendarEvent,
    ConferenceRecord,
    DirectoryUser,
    Transcript,
    TranscriptRef,
    TranscriptSegment,
)

FIXTURE_DIR = Path(__file__).parent
BOT_EMAIL = "orcabot@orcarehab.com"
ORG_DOMAIN = "orcarehab.com"

EVENT_KEYS = (
    "single",
    "recurring_1",
    "recurring_2",
    "recurring_3",
    "rescheduled_before",
    "rescheduled_after",
    "cancelled",
    "external_organizer",
    "external_participant",
    "hr_sensitive",
)


@cache
def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
    return data


def load_calendar_events() -> dict[str, CalendarEvent]:
    return {
        key: CalendarEvent.model_validate(raw)
        for key, raw in _load("calendar_events.json")["events"].items()
    }


def load_people() -> list[DirectoryUser]:
    return [DirectoryUser.model_validate(p) for p in _load("people.json")["people"]]


def load_external_emails() -> list[str]:
    return [p["email"] for p in _load("people.json")["externals"]]


def load_conference_records() -> dict[str, ConferenceRecord]:
    return {
        key: ConferenceRecord.model_validate(raw)
        for key, raw in _load("transcripts_meta.json")["conference_records"].items()
    }


def load_transcript_refs() -> dict[str, TranscriptRef]:
    out: dict[str, TranscriptRef] = {}
    for key, raw in _load("transcripts_meta.json")["transcripts"].items():
        fields = {k: v for k, v in raw.items() if k != "segment_count"}
        out[key] = TranscriptRef.model_validate(fields)
    return out


def events_without_transcript() -> list[str]:
    return list(_load("transcripts_meta.json")["no_transcript"])


_LINES = (
    ("Alex Rivera", "Thanks everyone. Today we review the synthetic Q1 planning items."),
    ("Jordan Lee", "The scheduling dashboard draft is ready for review."),
    ("Alex Rivera", "Decision: we will pilot the new dashboard with one team in January."),
    ("Jordan Lee", "Action item: I will send the pilot checklist by Friday."),
    ("Alex Rivera", "Open question: do we need IT sign-off before the pilot?"),
    ("Jordan Lee", "I will check with IT and follow up."),
)


def synthetic_transcript(
    ref: TranscriptRef | None = None, *, segments: int = len(_LINES)
) -> Transcript:
    """A small, deterministic, obviously-fake transcript (no PHI, fictional speakers)."""
    ref = ref or TranscriptRef(
        source=TranscriptSourceKind.MOCK,
        conference_record_name="conferenceRecords/synth-cr-single",
        transcript_name="conferenceRecords/synth-cr-single/transcripts/t1",
    )
    start = ref.start_time
    segs = []
    for i in range(segments):
        speaker, text = _LINES[i % len(_LINES)]
        seg_start = start + timedelta(seconds=30 * i) if start else None
        segs.append(
            TranscriptSegment(ref=f"T{i + 1:04d}", speaker=speaker, text=text, start_time=seg_start)
        )
    return Transcript(ref=ref, segments=tuple(segs), language="en")
