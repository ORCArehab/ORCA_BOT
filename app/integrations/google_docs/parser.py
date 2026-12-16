"""Parse the text of a Google Meet transcript Google Doc into segments.

Observed Meet transcript Doc layout (REQUIRES LIVE VERIFICATION against the tenant — Google
does not document the format and it has changed over time)::

    <Meeting title> - Transcript                 <- header (skipped)
    Attendees                                     <- header (skipped)
    Alex Rivera, Jamie Chen, ...                  <- header (skipped)
    Transcript                                    <- optional marker (start of body)
    00:00:00                                      <- timestamp line (offset from start)
    Alex Rivera: Good morning everyone.           <- "Speaker: text"
    continuation line without a speaker prefix    <- appended to previous segment
    Meeting ended after 00:31:12 👋               <- footer (skipped)
    This editable transcript was computer generated and might contain errors. ...

If a timestamp line was seen and ``base_time`` is given, segments get ``start_time =
base_time + offset`` of the last timestamp seen.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from app.domain.models import TranscriptSegment

_TS_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")
_SPEAKER_RE = re.compile(r"^(?P<speaker>[^:\n]{1,80}?):\s+(?P<text>\S.*)$")
_FOOTER_PREFIXES = (
    "meeting ended after",
    "transcription ended after",
    "this editable transcript was computer generated",
    "transcript ended",
)
_BODY_MARKERS = {"transcript"}
_HEADER_WORDS = {"attendees", "attendee"}


def _offset(line: str) -> timedelta | None:
    m = _TS_RE.match(line)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    return timedelta(hours=hours, minutes=int(m.group(2)), seconds=int(m.group(3)))


def parse_transcript_lines(lines: Iterable[str], *, base_time: datetime | None = None
                           ) -> Sequence[TranscriptSegment]:
    raw = [ln.replace("\u000b", " ").strip() for ln in lines]
    raw = [ln for ln in raw if ln]
    # Find start of body: first timestamp line or a lone "Transcript" marker.
    start = 0
    for i, ln in enumerate(raw):
        if _offset(ln) is not None or ln.lower() in _BODY_MARKERS:
            start = i
            break
    else:
        # No markers at all: skip leading header-ish lines that have no "Speaker:" shape.
        while start < len(raw) and not _SPEAKER_RE.match(raw[start]):
            start += 1

    segments: list[dict[str, object]] = []
    current_offset: timedelta | None = None
    for ln in raw[start:]:
        low = ln.lower()
        if low in _BODY_MARKERS or low in _HEADER_WORDS:
            continue
        if any(low.startswith(p) for p in _FOOTER_PREFIXES):
            continue
        off = _offset(ln)
        if off is not None:
            current_offset = off
            continue
        m = _SPEAKER_RE.match(ln)
        if m:
            segments.append({"speaker": m.group("speaker").strip(),
                             "text": m.group("text").strip(), "offset": current_offset})
        elif segments:
            segments[-1]["text"] = f"{segments[-1]['text']} {ln}"
        else:
            segments.append({"speaker": None, "text": ln, "offset": current_offset})

    out: list[TranscriptSegment] = []
    for i, seg in enumerate(segments, start=1):
        seg_off = seg["offset"]
        start_time = (base_time + seg_off
                      if base_time is not None and isinstance(seg_off, timedelta) else None)
        speaker = seg["speaker"]
        out.append(TranscriptSegment(
            ref=f"T{i:04d}",
            speaker=speaker if isinstance(speaker, str) else None,
            text=str(seg["text"]),
            start_time=start_time,
        ))
    return out
