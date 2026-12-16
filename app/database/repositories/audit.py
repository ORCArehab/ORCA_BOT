"""Audit trail repository (append-only)."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select

from app.database.models import AuditEvent
from app.database.repositories.base import FRESH, SqlAlchemyRepository, clip
from app.domain.models import AuditRecord


class SqlAlchemyAuditRepository(SqlAlchemyRepository):
    async def append(self, record: AuditRecord, *, request_id: str | None = None) -> None:
        """Insert one audit row. ``record.details`` must already be redacted by the caller
        (A6 AuditLogger); this layer never adds transcript text or secrets."""
        self.session.add(
            AuditEvent(
                occurred_at=record.occurred_at or self.now(),
                action=record.action,
                actor=clip(record.actor, 320) or "system",
                meeting_instance_id=record.meeting_instance_id,
                target=clip(record.target, 512),
                details=dict(record.details),
                request_id=clip(request_id, 64),
            )
        )
        await self._flush()

    async def list_for_instance(self, instance_id: UUID, *, limit: int = 1000
                                ) -> Sequence[AuditEvent]:
        stmt = (
            select(AuditEvent)
            .where(AuditEvent.meeting_instance_id == instance_id)
            .order_by(AuditEvent.occurred_at, AuditEvent.id)
            .limit(limit)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()
