"""Google Cloud Speech-to-Text v2 batch transcription (with speaker diarization) via GCS.

Flow: upload the call recording to ``gs://{bucket}/audio/...`` -> ``recognizers/_:batchRecognize``
(long-running operation, output JSON written to ``gs://{bucket}/stt/...``) -> poll the
operation -> read the JSON result as transcript segments. Audio is deleted as soon as the
result exists; the result (transcript text) is bound by the bucket lifecycle rule
(= transcript retention) and the app's retention handling.

Authentication: the Cloud Run runtime service account (ADC, ``cloud-platform`` scope) — not
the bot user. Response bodies are never logged.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from app.core.exceptions import (
    ConfigurationError,
    NotFoundError,
    TranscriptUnavailable,
)
from app.domain.models import SpeechJob, SpeechJobStatus, TranscriptSegment
from app.integrations.google_common.client import GoogleApiClient

logger = logging.getLogger(__name__)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GCS_API = "https://storage.googleapis.com"
_GS_RE = re.compile(r"^gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])/(.+)$")
_OBJECT_RE = re.compile(r"^[A-Za-z0-9._/-]{1,900}$")
_OPERATION_RE = re.compile(r"^projects/[^/]+/locations/[^/]+/operations/[A-Za-z0-9_-]+$")
MAX_SEGMENT_WORDS = 120


def parse_gs_uri(uri: str) -> tuple[str, str]:
    m = _GS_RE.match(uri or "")
    if not m:
        raise ValueError("not a gs:// URI")
    return m.group(1), m.group(2)


def speech_host(location: str) -> str:
    return "https://speech.googleapis.com" if location == "global" else (
        f"https://{location}-speech.googleapis.com")


def _offset_seconds(value: Any) -> float | None:
    """Duration JSON ("12.340s" or {"seconds": "12", "nanos": 340000000})."""
    if isinstance(value, str) and value.endswith("s"):
        try:
            return float(value[:-1])
        except ValueError:
            return None
    if isinstance(value, dict):
        try:
            return float(value.get("seconds", 0) or 0) + float(value.get("nanos", 0) or 0) / 1e9
        except (TypeError, ValueError):
            return None
    return None


def segments_from_result(data: dict[str, Any], *, started_at: datetime | None
                         ) -> tuple[TranscriptSegment, ...]:
    """Convert a BatchRecognize JSON result into ordered, citation-ready segments.

    Consecutive words with the same diarization ``speakerLabel`` form one segment ("Speaker
    N"); without word-level labels each result becomes one segment with an unknown speaker.
    Speaker labels are anonymous: they never identify a person.
    """
    pieces: list[tuple[str | None, str, float | None, float | None]] = []
    for result in data.get("results") or []:
        if not isinstance(result, dict):
            continue
        alternatives = result.get("alternatives") or []
        if not alternatives or not isinstance(alternatives[0], dict):
            continue
        alt = alternatives[0]
        words = [w for w in alt.get("words") or [] if isinstance(w, dict) and w.get("word")]
        if words and any(w.get("speakerLabel") for w in words):
            current: list[dict[str, Any]] = []
            for w in words:
                label = str(w.get("speakerLabel") or "") or None
                prev = (str(current[-1].get("speakerLabel") or "") or None) if current else None
                if current and (label != prev or len(current) >= MAX_SEGMENT_WORDS):
                    pieces.append(_piece(current))
                    current = []
                current.append(w)
            if current:
                pieces.append(_piece(current))
        else:
            text = str(alt.get("transcript") or "").strip()
            if text:
                pieces.append((None, text, None, _offset_seconds(result.get("resultEndOffset"))))

    segments: list[TranscriptSegment] = []
    for speaker, text, start, end in pieces:
        if not text:
            continue
        segments.append(TranscriptSegment(
            ref=f"T{len(segments) + 1:04d}",
            speaker=f"Speaker {speaker}" if speaker else None,
            text=text,
            start_time=(started_at + timedelta(seconds=start)
                        if started_at is not None and start is not None else None),
            end_time=(started_at + timedelta(seconds=end)
                      if started_at is not None and end is not None else None),
        ))
    return tuple(segments)


def _piece(words: list[dict[str, Any]]) -> tuple[str | None, str, float | None, float | None]:
    label = str(words[0].get("speakerLabel") or "") or None
    text = " ".join(str(w["word"]).strip() for w in words).strip()
    return (label, text, _offset_seconds(words[0].get("startOffset")),
            _offset_seconds(words[-1].get("endOffset")))


class GoogleSpeechTranscriber:
    """Implements ``app.domain.ports.SpeechTranscriber``."""

    def __init__(self, api: GoogleApiClient, *, project: str, location: str, model: str,
                 language_codes: list[str], bucket: str, diarization: bool = True,
                 min_speakers: int = 1, max_speakers: int = 10) -> None:
        if not project or not bucket:
            raise ConfigurationError("speech project and transcription bucket are required")
        self._api = api
        self._project = project
        self._location = location
        self._model = model
        self._languages = language_codes or ["en-US"]
        self._bucket = bucket
        self._diarization = diarization
        self._min_speakers = max(1, min_speakers)
        self._max_speakers = max(self._min_speakers, max_speakers)

    # ------------------------------------------------------------------ GCS
    def _check_object(self, name: str) -> str:
        if not _OBJECT_RE.match(name) or ".." in name:
            raise ValueError("invalid object name")
        return name

    def _own(self, uri: str) -> tuple[str, str]:
        bucket, name = parse_gs_uri(uri)
        if bucket != self._bucket:
            raise ValueError("object outside the transcription bucket")
        return bucket, self._check_object(name)

    async def _upload(self, name: str, data: bytes, content_type: str) -> str:
        self._check_object(name)
        await self._api.request(
            "POST", f"{GCS_API}/upload/storage/v1/b/{self._bucket}/o",
            params={"uploadType": "media", "name": name},
            headers={"Content-Type": content_type}, content=data)
        return f"gs://{self._bucket}/{name}"

    async def delete(self, uri: str) -> None:
        bucket, name = self._own(uri)
        try:
            await self._api.delete(f"{GCS_API}/storage/v1/b/{bucket}/o/{quote(name, safe='')}")
        except NotFoundError:
            return

    # ------------------------------------------------------------------ Speech-to-Text
    def _config(self) -> dict[str, Any]:
        features: dict[str, Any] = {"enableAutomaticPunctuation": True,
                                    "enableWordTimeOffsets": True}
        if self._diarization:
            features["diarizationConfig"] = {"minSpeakerCount": self._min_speakers,
                                             "maxSpeakerCount": self._max_speakers}
        return {"autoDecodingConfig": {}, "model": self._model,
                "languageCodes": list(self._languages), "features": features}

    async def submit(self, *, object_name: str, audio: bytes, content_type: str) -> SpeechJob:
        audio_uri = await self._upload(f"audio/{object_name}", audio, content_type)
        return await self._start(audio_uri, object_name)

    async def submit_uri(self, *, audio_uri: str, object_name: str) -> SpeechJob:
        bucket, name = parse_gs_uri(audio_uri)
        if bucket != self._bucket or not name.startswith("audio/"):
            raise ConfigurationError("audio must be in the transcription bucket under audio/")
        self._check_object(name)
        return await self._start(audio_uri, object_name)

    async def _start(self, audio_uri: str, object_name: str) -> SpeechJob:
        prefix = f"gs://{self._bucket}/stt/{self._check_object(object_name)}/"
        url = (f"{speech_host(self._location)}/v2/projects/{self._project}/locations/"
               f"{self._location}/recognizers/_:batchRecognize")
        op = await self._api.post_json(url, json={
            "config": self._config(),
            "files": [{"uri": audio_uri}],
            "recognitionOutputConfig": {"gcsOutputConfig": {"uri": prefix}},
        })
        name = str(op.get("name") or "")
        if not _OPERATION_RE.match(name):
            raise TranscriptUnavailable("Speech-to-Text returned no operation")
        logger.info("speech_batch_submitted", extra={"operation": name})
        return SpeechJob(operation_name=name, audio_uri=audio_uri, output_uri_prefix=prefix)

    async def poll(self, operation_name: str) -> SpeechJobStatus:
        if not _OPERATION_RE.match(operation_name):
            raise ValueError("invalid operation name")
        op = await self._api.get_json(f"{speech_host(self._location)}/v2/{operation_name}")
        if not op.get("done"):
            return SpeechJobStatus(done=False)
        if isinstance(op.get("error"), dict):
            return SpeechJobStatus(done=True, error=f"operation_error_{op['error'].get('code')}")
        results = (op.get("response") or {}).get("results") or {}
        for file_result in results.values():
            if not isinstance(file_result, dict):
                continue
            if isinstance(file_result.get("error"), dict) and file_result["error"].get("code"):
                return SpeechJobStatus(
                    done=True, error=f"file_error_{file_result['error'].get('code')}")
            uri = ((file_result.get("cloudStorageResult") or {}).get("uri")
                   or file_result.get("uri"))
            if isinstance(uri, str) and uri.startswith("gs://"):
                return SpeechJobStatus(done=True, result_uri=uri)
        return SpeechJobStatus(done=True, error="no_result")

    async def load_segments(self, result_uri: str, *, started_at: datetime | None
                            ) -> tuple[TranscriptSegment, ...]:
        bucket, name = self._own(result_uri)
        try:
            data = await self._api.get_json(
                f"{GCS_API}/storage/v1/b/{bucket}/o/{quote(name, safe='')}",
                params={"alt": "media"})
        except NotFoundError as exc:
            raise TranscriptUnavailable("phone transcript result no longer exists") from exc
        return segments_from_result(data, started_at=started_at)
