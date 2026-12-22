"""In-memory telephony + speech adapters (MOCK mode and tests). No network, synthetic data."""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.exceptions import TranscriptUnavailable
from app.domain.models import SpeechJob, SpeechJobStatus, TranscriptSegment
from app.integrations.telephony.speech import parse_gs_uri, segments_from_result
from app.integrations.telephony.twilio import signature_valid

MOCK_TWILIO_AUTH_TOKEN = "mock-twilio-auth-token"  # noqa: S105 - synthetic, MOCK only
MOCK_BUCKET = "orca-ai-mock-transcription"
MOCK_AUDIO = b"ID3-synthetic-call-audio"


def _words(speaker: str, text: str, start: float) -> tuple[list[dict[str, Any]], float]:
    out: list[dict[str, Any]] = []
    t = start
    for w in text.split():
        out.append({"word": w, "startOffset": f"{t:.2f}s", "endOffset": f"{t + 0.4:.2f}s",
                    "speakerLabel": speaker})
        t += 0.45
    return out, t + 0.6


def synthetic_stt_result() -> dict[str, Any]:
    """A short synthetic, diarized meeting (no real people or data)."""
    lines = [
        ("1", "Good morning everyone. This is the synthetic weekly operations sync."),
        ("2", "The front desk schedule for next week is ready for review."),
        ("1", "We decided to move the staff training to Thursday afternoon."),
        ("2", "I will send the updated training agenda by Friday."),
        ("1", "Great. Any open questions? None. Thanks everyone."),
    ]
    results = []
    t = 9.0  # announcement + PIN entry
    for speaker, text in lines:
        words, t_next = _words(speaker, text, t)
        results.append({"alternatives": [{"transcript": text, "confidence": 0.93,
                                          "words": words}],
                        "resultEndOffset": f"{t_next:.2f}s", "languageCode": "en-us"})
        t = t_next
    return {"results": results}


@dataclass
class PlacedCall:
    call_sid: str
    to: str
    send_digits: str
    twiml: str
    time_limit_seconds: int
    status_callback: str
    recording_callback: str
    hung_up: bool = False


@dataclass
class MockTelephony:
    """``TelephonyClient`` fake. ``fail_next`` makes the next ``place_call`` raise it."""

    provider: str = "mock"
    auth_token: str = MOCK_TWILIO_AUTH_TOKEN
    calls: list[PlacedCall] = field(default_factory=list)
    recordings: dict[str, bytes] = field(default_factory=dict)
    deleted_recordings: list[str] = field(default_factory=list)
    fail_next: Exception | None = None

    @staticmethod
    def _sid(prefix: str) -> str:
        return prefix + uuid.uuid4().hex

    async def place_call(self, *, to: str, send_digits: str, twiml: str,
                         time_limit_seconds: int, status_callback: str,
                         recording_callback: str, call_key: str | None = None) -> str:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        sid = self._sid("CA")
        self.calls.append(PlacedCall(sid, to, send_digits, twiml, time_limit_seconds,
                                     status_callback, recording_callback))
        return sid

    def add_recording(self, data: bytes = MOCK_AUDIO) -> str:
        sid = self._sid("RE")
        self.recordings[sid] = data
        return sid

    async def hang_up(self, call_sid: str) -> None:
        for call in self.calls:
            if call.call_sid == call_sid:
                call.hung_up = True

    async def download_recording(self, recording_sid: str) -> tuple[bytes, str]:
        if recording_sid not in self.recordings:
            from app.core.exceptions import PermanentExternalError

            raise PermanentExternalError("unknown recording")
        return self.recordings[recording_sid], "audio/mpeg"

    async def delete_recording(self, recording_sid: str) -> None:
        if self.recordings.pop(recording_sid, None) is not None:
            self.deleted_recordings.append(recording_sid)

    async def verify_signature(self, url: str, params: dict[str, str],
                               signature: str | None) -> bool:
        return signature_valid(self.auth_token, url, params, signature)


@dataclass
class MockSpeech:
    """``SpeechTranscriber`` fake. Operations finish after ``polls_until_done`` polls."""

    bucket: str = MOCK_BUCKET
    polls_until_done: int = 1
    result: dict[str, Any] = field(default_factory=synthetic_stt_result)
    error: str | None = None
    objects: dict[str, Any] = field(default_factory=dict)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    async def submit(self, *, object_name: str, audio: bytes, content_type: str) -> SpeechJob:
        audio_uri = f"gs://{self.bucket}/audio/{object_name}"
        self.objects[audio_uri] = audio
        prefix = f"gs://{self.bucket}/stt/{object_name}/"
        name = f"projects/mock/locations/us/operations/op{next(self._ids)}"
        self.operations[name] = {"polls": 0, "prefix": prefix}
        return SpeechJob(operation_name=name, audio_uri=audio_uri, output_uri_prefix=prefix)

    async def submit_uri(self, *, audio_uri: str, object_name: str) -> SpeechJob:
        if not audio_uri.startswith(f"gs://{self.bucket}/audio/"):
            from app.core.exceptions import ConfigurationError

            raise ConfigurationError("audio must be in the transcription bucket under audio/")
        self.objects.setdefault(audio_uri, MOCK_AUDIO)
        prefix = f"gs://{self.bucket}/stt/{object_name}/"
        name = f"projects/mock/locations/us/operations/op{next(self._ids)}"
        self.operations[name] = {"polls": 0, "prefix": prefix}
        return SpeechJob(operation_name=name, audio_uri=audio_uri, output_uri_prefix=prefix)

    async def poll(self, operation_name: str) -> SpeechJobStatus:
        op = self.operations[operation_name]
        op["polls"] += 1
        if op["polls"] < self.polls_until_done:
            return SpeechJobStatus(done=False)
        if self.error:
            return SpeechJobStatus(done=True, error=self.error)
        uri = op["prefix"] + "result.json"
        self.objects.setdefault(uri, self.result)
        return SpeechJobStatus(done=True, result_uri=uri)

    async def load_segments(self, result_uri: str, *, started_at: datetime | None
                            ) -> tuple[TranscriptSegment, ...]:
        parse_gs_uri(result_uri)
        data = self.objects.get(result_uri)
        if not isinstance(data, dict):
            raise TranscriptUnavailable("phone transcript result no longer exists")
        return segments_from_result(data, started_at=started_at)

    async def delete(self, uri: str) -> None:
        self.objects.pop(uri, None)
