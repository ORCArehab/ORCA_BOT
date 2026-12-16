"""Transcript discovery + retrieval with source fallback (``TranscriptService``).

Association rule (ARCHITECTURE §4): a transcript belongs to a meeting *instance* only via a
conference record whose ``start_time`` lies inside the instance's scheduled window
``[start - before, end + after]`` (default 30 / 60 minutes); the record whose start is
closest to the scheduled start wins. If the instance is already bound to a conference record
(``instance.conference_record_name``) exactly that record is used. A Meet space alone is
NEVER sufficient (spaces are reused by every occurrence of a recurring meeting).

Sources, in order:

1. Meet REST ``conferenceRecords.transcripts`` (+ ``entries``) — primary.
2. The instance's own Calendar event attachment (Google Docs transcript) -> Docs API.

Errors: Meet denied AND (Calendar/Docs fallback denied, or no transcript attachment appeared
within ``docs_fallback_grace`` after the scheduled end) -> ``TranscriptAccessDenied``;
nothing found yet -> ``None``. A Docs 403 is only observable in ``fetch``, which raises
``TranscriptAccessDenied`` too.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.core.exceptions import (
    AuthorizationError,
    NotFoundError,
    TranscriptAccessDenied,
    TranscriptNotReady,
    TranscriptUnavailable,
)
from app.domain.enums import TranscriptSourceKind
from app.domain.models import (
    CalendarEvent,
    ConferenceRecord,
    EventAttachment,
    Transcript,
    TranscriptRef,
    TranscriptSegment,
)
from app.domain.ports import CalendarClient, Clock, DocsClient, MeetClient

if TYPE_CHECKING:
    from app.database.models import MeetingInstance

logger = logging.getLogger(__name__)

DOCS_MIME = "application/vnd.google-apps.document"
_TRANSCRIPT_TITLE_WORDS = ("transcript", "transcripción", "transcription", "transkript")


def is_transcript_attachment(att: EventAttachment) -> bool:
    if att.mime_type != DOCS_MIME or not att.file_id:
        return False
    title = (att.title or "").lower()
    return any(w in title for w in _TRANSCRIPT_TITLE_WORDS)


def select_conference_record(
    records: Sequence[ConferenceRecord], *, space_name: str | None, start: datetime,
    end: datetime | None, before: timedelta, after: timedelta,
) -> ConferenceRecord | None:
    """Pure association rule (unit-tested): closest start inside the window wins."""
    lo = start - before
    hi = (end or start) + after
    candidates = [
        r for r in records
        if lo <= r.start_time <= hi and (space_name is None or r.space_name == space_name)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda r: (abs((r.start_time - start).total_seconds()), r.name))


def select_transcript(refs: Sequence[TranscriptRef], *, now: datetime | None = None,
                      ended_grace: timedelta | None = None) -> TranscriptRef | None:
    """Pick the transcript to use for a conference.

    FILE_GENERATED wins (earliest start first). ENDED (entries complete-ish but the Doc not
    yet generated) is only accepted once ``ended_grace`` has passed since its end time — a
    safety net if file generation never completes — and only when ``now`` is given.
    STARTED is never used (partial content must not reach the AI).
    """
    def key(r: TranscriptRef) -> tuple[datetime, str]:
        return (r.start_time or datetime.max.replace(tzinfo=UTC), r.transcript_name or "")

    generated = [r for r in refs if r.state == "FILE_GENERATED"]
    if generated:
        return min(generated, key=key)
    if now is None or ended_grace is None:
        return None
    stale_ended = [r for r in refs if r.state == "ENDED" and r.end_time is not None
                   and now >= r.end_time + ended_grace]
    return min(stale_ended, key=key) if stale_ended else None


class DefaultTranscriptService:
    """``TranscriptService`` over the Calendar, Meet and Docs ports."""

    def __init__(
        self,
        *,
        calendar: CalendarClient,
        meet: MeetClient,
        docs: DocsClient,
        clock: Clock,
        window_before: timedelta = timedelta(minutes=30),
        window_after: timedelta = timedelta(minutes=60),
        docs_fallback_grace: timedelta = timedelta(hours=2),
        ended_grace: timedelta = timedelta(hours=3),
    ) -> None:
        self._ended_grace = ended_grace
        self._docs_grace = docs_fallback_grace
        self._calendar = calendar
        self._meet = meet
        self._docs = docs
        self._clock = clock
        self._before = window_before
        self._after = window_after

    # ------------------------------------------------------------------ discovery
    async def find_transcript(self, instance: MeetingInstance) -> TranscriptRef | None:
        meet_denied = False
        record: ConferenceRecord | None = None
        meet_ref: TranscriptRef | None = None
        try:
            record = await self._find_record(instance)
            if record is not None:
                meet_ref = select_transcript(await self._meet.list_transcripts(record.name),
                                             now=self._clock.now(),
                                             ended_grace=self._ended_grace)
        except AuthorizationError:
            meet_denied = True
            logger.info("transcript_meet_access_denied",
                        extra={"meeting_instance_id": str(instance.id)})
        if meet_ref is not None:
            return meet_ref

        docs_ref, calendar_denied = await self._find_docs_attachment(instance, record)
        if docs_ref is not None:
            return docs_ref
        if meet_denied and (calendar_denied or self._grace_elapsed(instance)):
            # Meet denied and the Docs fallback is denied too, or never appeared within the
            # grace period after the scheduled end -> definitive access denial.
            raise TranscriptAccessDenied("Bot cannot access the transcript for this meeting")
        return None

    def _grace_elapsed(self, instance: MeetingInstance) -> bool:
        end = instance.end_time or instance.start_time
        if end is None:
            return True
        return self._clock.now() >= end + self._docs_grace

    async def _find_record(self, instance: MeetingInstance) -> ConferenceRecord | None:
        if instance.conference_record_name:
            rec = await self._meet.get_conference_record(instance.conference_record_name)
            if rec is not None and instance.meet_space_name and \
                    rec.space_name != instance.meet_space_name:
                logger.error("transcript_bound_record_space_mismatch",
                             extra={"meeting_instance_id": str(instance.id)})
                return None
            return rec
        if instance.start_time is None:
            return None
        space = instance.meet_space_name
        if space is None and instance.meeting_code:
            space = await self._meet.resolve_space(instance.meeting_code)
        if space is None:
            return None
        end = instance.end_time or instance.start_time
        records = await self._meet.list_conference_records(
            space,
            start_after=instance.start_time - self._before,
            start_before=end + self._after,
        )
        rec = select_conference_record(records, space_name=space, start=instance.start_time,
                                       end=instance.end_time, before=self._before,
                                       after=self._after)
        if rec is None and records:
            logger.info("transcript_no_record_in_window",
                        extra={"meeting_instance_id": str(instance.id),
                               "records_seen": len(records)})
        return rec

    async def _find_docs_attachment(self, instance: MeetingInstance,
                                    record: ConferenceRecord | None
                                    ) -> tuple[TranscriptRef | None, bool]:
        """Return (ref, calendar_denied). Uses THIS instance's event only."""
        try:
            event: CalendarEvent | None = await self._calendar.get_event(
                instance.calendar_event_id)
        except AuthorizationError:
            return None, True
        except NotFoundError:
            return None, False
        if event is None or event.event_id != instance.calendar_event_id:
            return None, False
        candidates = [a for a in event.attachments if is_transcript_attachment(a)]
        if not candidates:
            return None, False
        att = candidates[-1]  # Calendar appends; the newest transcript is last
        return TranscriptRef(
            source=TranscriptSourceKind.DOCS_ATTACHMENT,
            conference_record_name=record.name if record else None,
            docs_document_id=att.file_id,
            export_uri=att.file_url,
            state="FILE_GENERATED",
            start_time=record.start_time if record else None,
            end_time=record.end_time if record else None,
        ), False

    # ------------------------------------------------------------------ retrieval
    async def fetch(self, ref: TranscriptRef, *, instance: MeetingInstance | None = None
                    ) -> Transcript:
        """Retrieve transcript content for ``ref``.

        ``instance`` (optional, recommended) enables the Calendar-attachment fallback when
        Meet REST is denied/unavailable and ``ref`` carries no Docs id (e.g. a ref built from
        a ``transcript.fileGenerated`` event). Only THAT instance's own event is consulted.
        Content read from a Google Doc is returned with ``ref.source=DOCS_ATTACHMENT``.
        """
        if ref.source in (TranscriptSourceKind.MEET_API, TranscriptSourceKind.MOCK):
            return await self._fetch_meet(ref, instance)
        if ref.source == TranscriptSourceKind.DOCS_ATTACHMENT:
            return Transcript(ref=ref, segments=await self._fetch_docs(ref))
        raise TranscriptUnavailable(f"Unsupported transcript source {ref.source}")

    async def _fetch_meet(self, ref: TranscriptRef, instance: MeetingInstance | None
                          ) -> Transcript:
        if not ref.transcript_name:
            if instance is not None:
                return await self._docs_fallback(ref, instance, TranscriptUnavailable(
                    "Transcript reference has no transcript name"))
            raise TranscriptUnavailable("Transcript reference has no transcript name")
        try:
            segments = tuple(await self._meet.list_transcript_entries(ref.transcript_name))
        except AuthorizationError as exc:
            logger.info("transcript_meet_entries_denied_trying_docs")
            return await self._docs_fallback(ref, instance, TranscriptAccessDenied(
                "Bot cannot read Meet transcript entries"), cause=exc)
        except NotFoundError as exc:
            # Entries are deleted 30 days after the conference -> try the Doc.
            return await self._docs_fallback(ref, instance, TranscriptUnavailable(
                "Meet transcript entries no longer exist"), cause=exc)
        if not segments:
            if ref.state != "FILE_GENERATED":
                raise TranscriptNotReady("Transcript has no entries yet")
            return await self._docs_fallback(ref, instance,
                                             TranscriptUnavailable("Transcript is empty"))
        return Transcript(ref=ref, segments=segments, language=None)

    async def _docs_fallback(self, ref: TranscriptRef, instance: MeetingInstance | None,
                             failure: Exception, *, cause: Exception | None = None
                             ) -> Transcript:
        """Try (1) the Doc linked from the Meet transcript (``docsDestination``), then
        (2) the transcript Doc attached to THIS instance's Calendar event. If neither yields
        content, raise: access denial wins over "unavailable"/"not ready"."""
        errors: list[Exception] = [failure]
        tried: set[str] = set()

        async def attempt(cand: TranscriptRef) -> Transcript | None:
            doc_id = cand.docs_document_id
            if not doc_id or doc_id in tried:
                return None
            tried.add(doc_id)
            try:
                segments = await self._fetch_docs(cand)
            except (TranscriptAccessDenied, TranscriptUnavailable, TranscriptNotReady) as exc:
                errors.append(exc)
                return None
            logger.info("transcript_docs_fallback_used", extra={"segment_count": len(segments)})
            return Transcript(ref=cand, segments=segments)

        linked = ref.model_copy(update={"source": TranscriptSourceKind.DOCS_ATTACHMENT})
        result = await attempt(linked)
        if result is None and instance is not None:
            att_ref, _calendar_denied = await self._find_docs_attachment(instance, None)
            if att_ref is not None:
                result = await attempt(att_ref.model_copy(update={
                    "conference_record_name": ref.conference_record_name,
                    "transcript_name": ref.transcript_name,
                    "start_time": ref.start_time, "end_time": ref.end_time}))
        if result is not None:
            return result
        denied = next((e for e in errors if isinstance(e, TranscriptAccessDenied)), None)
        raise (denied or errors[-1]) from cause

    async def _fetch_docs(self, ref: TranscriptRef) -> tuple[TranscriptSegment, ...]:
        if not ref.docs_document_id:
            raise TranscriptUnavailable("Transcript reference has no document id")
        try:
            segments = tuple(await self._docs.get_document_segments(ref.docs_document_id))
        except AuthorizationError as exc:
            raise TranscriptAccessDenied("Bot cannot read the transcript document") from exc
        except NotFoundError as exc:
            raise TranscriptUnavailable("Transcript document not found") from exc
        if not segments:
            raise TranscriptNotReady("Transcript document is empty")
        return segments
