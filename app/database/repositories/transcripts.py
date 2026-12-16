"""Transcript reference + (optional, policy-gated) content repository."""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import MeetingTranscript
from app.database.repositories.base import FRESH, SqlAlchemyRepository
from app.domain.enums import TranscriptPersistence
from app.domain.models import Transcript, TranscriptRef
from app.domain.ports import Clock

logger = logging.getLogger(__name__)


def transcript_sha256(transcript: Transcript) -> str:
    """Canonical content hash: sha256 of ``Transcript.text`` (UTF-8). Use the same value for
    ``meeting_summaries.transcript_sha256`` so a summary can be tied to its exact input."""
    return hashlib.sha256(transcript.text.encode("utf-8")).hexdigest()


def _ref_values(ref: TranscriptRef) -> dict[str, Any]:
    return {
        "conference_record_name": ref.conference_record_name,
        "transcript_name": ref.transcript_name,
        "docs_document_id": ref.docs_document_id,
        "export_uri": ref.export_uri,
        "state": ref.state,
        "start_time": ref.start_time,
        "end_time": ref.end_time,
    }


class SqlAlchemyTranscriptRepository(SqlAlchemyRepository):
    """Persistence modes (settings.transcript_persistence) are enforced HERE as defence in
    depth, regardless of what the caller asks for:

    * REFERENCE_ONLY - only the Google reference + sha256 + segment count; ``content`` NULL.
    * TEMPORARY - content kept until ``min(expires_at, now + transcript_retention_days)``.
    * PERSISTENT - content kept until ``expires_at`` (None => until meeting data deletion).
    """

    def __init__(self, session: AsyncSession, clock: Clock, *,
                 persistence: TranscriptPersistence = TranscriptPersistence.REFERENCE_ONLY,
                 retention_days: int = 7) -> None:
        super().__init__(session, clock)
        self.persistence = persistence
        self.retention_days = retention_days

    async def _upsert(self, instance_id: UUID, ref: TranscriptRef, extra: dict[str, Any]
                      ) -> None:
        now = self.now()
        values = {**_ref_values(ref), **extra}
        stmt = pg_insert(MeetingTranscript).values(
            id=uuid.uuid4(),
            meeting_instance_id=instance_id,
            source=ref.source,
            created_at=now,
            updated_at=now,
            **values,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[MeetingTranscript.meeting_instance_id, MeetingTranscript.source],
            set_={**{k: stmt.excluded[k] for k in values}, "updated_at": now},
        )
        await self.session.execute(stmt)

    async def upsert_ref(self, instance_id: UUID, ref: TranscriptRef) -> None:
        """Store/refresh the reference for (instance, source). Never touches content."""
        await self._upsert(instance_id, ref, {})

    async def get_ref(self, instance_id: UUID) -> TranscriptRef | None:
        row = (
            await self.session.scalars(
                select(MeetingTranscript)
                .where(MeetingTranscript.meeting_instance_id == instance_id)
                .order_by(MeetingTranscript.updated_at.desc(), MeetingTranscript.id)
                .limit(1),
                execution_options=FRESH,
            )
        ).first()
        if row is None:
            return None
        return TranscriptRef(
            source=row.source,
            conference_record_name=row.conference_record_name,
            transcript_name=row.transcript_name,
            docs_document_id=row.docs_document_id,
            export_uri=row.export_uri,
            state=row.state,
            start_time=row.start_time,
            end_time=row.end_time,
        )

    async def store_content(self, instance_id: UUID, transcript: Transcript, *,
                            expires_at: datetime | None) -> None:
        now = self.now()
        sha = transcript_sha256(transcript)
        content: str | None
        expiry: datetime | None
        if self.persistence == TranscriptPersistence.REFERENCE_ONLY:
            content, expiry = None, None
        elif self.persistence == TranscriptPersistence.TEMPORARY:
            cap = now + timedelta(days=self.retention_days)
            content = transcript.model_dump_json()
            expiry = min(expires_at, cap) if expires_at is not None else cap
        else:
            content, expiry = transcript.model_dump_json(), expires_at
        await self._upsert(
            instance_id,
            transcript.ref,
            {
                "content": content,
                "content_sha256": sha,
                "segment_count": len(transcript.segments),
                "content_expires_at": expiry,
                "purged_at": None,
            },
        )
        logger.debug(
            "transcript stored",
            extra={
                "meeting_instance_id": str(instance_id),
                "persistence": self.persistence.value,
                "content_stored": content is not None,
                "segment_count": len(transcript.segments),
            },
        )

    async def load_content(self, instance_id: UUID) -> Transcript | None:
        """Stored content if present, not purged and not expired; else None."""
        now = self.now()
        row = (
            await self.session.scalars(
                select(MeetingTranscript)
                .where(
                    MeetingTranscript.meeting_instance_id == instance_id,
                    MeetingTranscript.content.is_not(None),
                    MeetingTranscript.purged_at.is_(None),
                    or_(
                        MeetingTranscript.content_expires_at.is_(None),
                        MeetingTranscript.content_expires_at > now,
                    ),
                )
                .order_by(MeetingTranscript.updated_at.desc(), MeetingTranscript.id)
                .limit(1),
                execution_options=FRESH,
            )
        ).first()
        if row is None or row.content is None:
            return None
        return Transcript.model_validate_json(row.content)

    async def purge_expired_returning(self, now: datetime) -> list[UUID]:
        """NULL the content of every expired row; returns affected meeting_instance_ids."""
        stmt = (
            update(MeetingTranscript)
            .where(
                MeetingTranscript.content.is_not(None),
                MeetingTranscript.content_expires_at <= now,
            )
            .values(content=None, purged_at=now, updated_at=now)
            .returning(MeetingTranscript.meeting_instance_id)
            .execution_options(synchronize_session=False)
        )
        return list((await self.session.scalars(stmt, execution_options=FRESH)).all())

    async def purge_expired(self, now: datetime) -> int:
        return len(await self.purge_expired_returning(now))
