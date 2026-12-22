"""Phone dial-in sessions (one bot call per meeting instance)."""

from __future__ import annotations

import uuid
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.database.models import PhoneSession
from app.database.repositories.base import FRESH, SqlAlchemyRepository
from app.domain.enums import PhoneSessionStatus


class SqlAlchemyPhoneSessionRepository(SqlAlchemyRepository):
    async def get_for_instance(self, instance_id: UUID, *, for_update: bool = False
                               ) -> PhoneSession | None:
        stmt = (select(PhoneSession).where(PhoneSession.meeting_instance_id == instance_id)
                .execution_options(populate_existing=True))
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def get_by_call_sid(self, call_sid: str, *, for_update: bool = False
                              ) -> PhoneSession | None:
        stmt = (select(PhoneSession).where(PhoneSession.call_sid == call_sid)
                .execution_options(populate_existing=True))
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def create(self, instance_id: UUID) -> tuple[PhoneSession, bool]:
        now = self.now()
        stmt = (
            pg_insert(PhoneSession)
            .values(id=uuid.uuid4(), meeting_instance_id=instance_id,
                    status=PhoneSessionStatus.PENDING, recording_deleted=False,
                    created_at=now, updated_at=now)
            .on_conflict_do_nothing(index_elements=[PhoneSession.meeting_instance_id])
            .returning(PhoneSession.id)
        )
        created = (await self.session.execute(stmt)).scalar_one_or_none() is not None
        row = await self.get_for_instance(instance_id, for_update=True)
        if row is None:  # pragma: no cover - the row was just inserted or already existed
            raise RuntimeError("phone session vanished")
        return row, created
