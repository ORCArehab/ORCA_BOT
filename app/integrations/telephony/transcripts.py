"""TranscriptService decorator: phone (Speech-to-Text) refs are read from the STT result;
everything else is delegated to the Google Meet/Docs transcript service."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.exceptions import TranscriptUnavailable
from app.domain.enums import TranscriptSourceKind
from app.domain.models import Transcript, TranscriptRef
from app.domain.ports import SpeechTranscriber, TranscriptService

if TYPE_CHECKING:
    from app.database.models import MeetingInstance


class PhoneAwareTranscriptService:
    def __init__(self, inner: TranscriptService, speech: SpeechTranscriber) -> None:
        self._inner = inner
        self._speech = speech

    async def find_transcript(self, instance: MeetingInstance) -> TranscriptRef | None:
        return await self._inner.find_transcript(instance)

    async def fetch(self, ref: TranscriptRef, *, instance: MeetingInstance | None = None
                    ) -> Transcript:
        if ref.source != TranscriptSourceKind.PHONE_STT:
            return await self._inner.fetch(ref, instance=instance)
        if not ref.transcript_name:
            raise TranscriptUnavailable("phone transcript reference has no result")
        segments = await self._speech.load_segments(ref.transcript_name,
                                                    started_at=ref.start_time)
        if not segments:
            raise TranscriptUnavailable("phone transcript is empty")
        return Transcript(ref=ref, segments=segments, language=None)
