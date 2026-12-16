"""Synthetic transcript fixtures (no real people, patients or meetings).

Usage from tests (fixtures dir is not a package; import by path)::

    loader = load_module("tests/fixtures/transcripts/loader.py")
    transcript, context = loader.load_fixture("staff_meeting_clear")
    transcript, context = loader.generate_long_meeting(segments=3000)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from app.domain.enums import TranscriptSourceKind
from app.domain.models import (
    CalendarAttendee,
    MeetingContext,
    Transcript,
    TranscriptRef,
    TranscriptSegment,
)

FIXTURE_DIR = Path(__file__).resolve().parent
_NS = UUID("6f1c2a52-6d0e-4a8e-9a43-0c0ffee00004")

FIXTURE_NAMES = (
    "staff_meeting_clear",
    "ambiguous_suggestions",
    "prompt_injection",
    "deadlines_relative_vs_explicit",
)


def load_raw(name: str) -> dict[str, Any]:
    data = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    assert data.get("synthetic") is True
    return data  # type: ignore[no-any-return]


def _context(name: str, meeting: dict[str, Any]) -> MeetingContext:
    return MeetingContext(
        meeting_instance_id=uuid5(_NS, name),
        title=meeting["title"],
        start=datetime.fromisoformat(meeting["start"]),
        end=datetime.fromisoformat(meeting["end"]),
        organizer_email=meeting["organizer_email"],
        attendees=tuple(
            CalendarAttendee(
                email=a["email"], display_name=a.get("display_name"),
                organizer=a.get("organizer", False), is_self=a.get("is_self", False),
            )
            for a in meeting["attendees"]
        ),
        timezone=meeting.get("timezone", "America/Los_Angeles"),
    )


def load_fixture(name: str) -> tuple[Transcript, MeetingContext]:
    data = load_raw(name)
    segments = tuple(
        TranscriptSegment(
            ref=s["ref"], speaker=s.get("speaker"), text=s["text"],
            start_time=datetime.fromisoformat(s["start_time"]) if s.get("start_time") else None,
            end_time=datetime.fromisoformat(s["end_time"]) if s.get("end_time") else None,
        )
        for s in data["segments"]
    )
    transcript = Transcript(
        ref=TranscriptRef(source=TranscriptSourceKind.MOCK, transcript_name=f"mock/{name}"),
        segments=segments,
        language="en",
    )
    return transcript, _context(name, data["meeting"])


_SPEAKERS = ("Alex Rivera", "Jordan Lee", "Priya Shah", "Sam Okafor")
_FILLER = (
    "Let's go through the caseload numbers for the {n} clinic location in some detail.",
    "The equipment maintenance log for room {n} shows the treadmill was serviced last month.",
    "Staffing for the evening shift at site {n} looks stable through the end of the quarter.",
    "We reviewed the documentation backlog item {n} and it is trending down slowly.",
    "Maybe we could pilot a shorter intake form at location {n} if staff agree.",
)


def generate_long_meeting(
    segments: int = 2500, *, decisions_every: int = 400, actions_every: int = 300
) -> tuple[Transcript, MeetingContext]:
    """Deterministic long synthetic meeting that exceeds typical context budgets.

    Inserts a decision every ``decisions_every`` segments and a first-person commitment every
    ``actions_every`` segments, plus one duplicated commitment so dedupe can be exercised.
    """
    start = datetime(2027, 1, 18, 17, 0, tzinfo=UTC)
    segs: list[TranscriptSegment] = []
    for i in range(1, segments + 1):
        speaker = _SPEAKERS[i % len(_SPEAKERS)]
        if i == actions_every + 1:  # deliberate restatement of the first commitment
            speaker = _SPEAKERS[actions_every % len(_SPEAKERS)]
            text = "I'll prepare the follow-up report for workstream 1."
        elif i % decisions_every == 0:
            text = f"We agreed to adopt revised workflow number {i // decisions_every}."
        elif i % actions_every == 0:
            text = f"I'll prepare the follow-up report for workstream {i // actions_every}."
        else:
            text = _FILLER[i % len(_FILLER)].format(n=i)
        segs.append(TranscriptSegment(
            ref=f"T{i:05d}", speaker=speaker, text=text,
            start_time=start + timedelta(seconds=10 * i),
        ))
    transcript = Transcript(
        ref=TranscriptRef(source=TranscriptSourceKind.MOCK, transcript_name="mock/long"),
        segments=tuple(segs),
        language="en",
    )
    context = MeetingContext(
        meeting_instance_id=uuid5(_NS, "long"),
        title="Quarterly Operations Planning (long)",
        start=start,
        end=start + timedelta(hours=8),
        organizer_email="alex.rivera@orcarehab.com",
        attendees=tuple(
            CalendarAttendee(email=f"{n.lower().replace(' ', '.')}@orcarehab.com",
                             display_name=n, organizer=(n == "Alex Rivera"))
            for n in _SPEAKERS
        ),
    )
    return transcript, context
