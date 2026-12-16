"""Calendar watch channels + Workspace Events subscriptions (+ calendar sync token)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.database.models import SUBSCRIPTION_KINDS, WorkspaceSubscription
from app.database.repositories.base import FRESH, SqlAlchemyRepository

WS = WorkspaceSubscription


def _check_kind(kind: str) -> None:
    if kind not in SUBSCRIPTION_KINDS:
        raise ValueError(f"unknown subscription kind {kind!r}")


class SqlAlchemySubscriptionRepository(SqlAlchemyRepository):
    async def upsert(self, kind: str, target_resource: str, *, external_id: str | None,
                     resource_id: str | None = None, expires_at: datetime | None = None,
                     meeting_instance_id: UUID | None = None) -> WorkspaceSubscription:
        """Insert or refresh (kind, target_resource). ``external_id``/``resource_id``/
        ``expires_at`` take the new values; ``meeting_instance_id`` is kept if not given;
        ``sync_token`` is preserved; ``last_message_number`` resets when the channel
        (external_id) changes because Calendar numbers messages per channel. Re-activates."""
        _check_kind(kind)
        now = self.now()
        stmt = pg_insert(WS).values(
            id=uuid.uuid4(),
            kind=kind,
            target_resource=target_resource,
            external_id=external_id,
            resource_id=resource_id,
            expires_at=expires_at,
            meeting_instance_id=meeting_instance_id,
            active=True,
            created_at=now,
            updated_at=now,
        )
        ex = stmt.excluded
        upsert = stmt.on_conflict_do_update(
            index_elements=[WS.kind, WS.target_resource],
            set_={
                "external_id": ex.external_id,
                "resource_id": ex.resource_id,
                "expires_at": ex.expires_at,
                "meeting_instance_id": func.coalesce(
                    ex.meeting_instance_id, WS.meeting_instance_id
                ),
                "last_message_number": case(
                    (WS.external_id.is_distinct_from(ex.external_id), None),
                    else_=WS.last_message_number,
                ),
                "active": True,
                "updated_at": now,
            },
        ).returning(WS)
        row: WorkspaceSubscription = (
            await self.session.scalars(upsert, execution_options={"populate_existing": True})
        ).one()
        return row

    async def get(self, kind: str, target_resource: str) -> WorkspaceSubscription | None:
        stmt = (
            select(WS)
            .where(WS.kind == kind, WS.target_resource == target_resource)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def get_by_external_id(self, external_id: str) -> WorkspaceSubscription | None:
        stmt = (
            select(WS)
            .where(WS.external_id == external_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def list_expiring(self, before: datetime) -> Sequence[WorkspaceSubscription]:
        stmt = (
            select(WS)
            .where(WS.active.is_(True), WS.expires_at.is_not(None), WS.expires_at < before)
            .order_by(WS.expires_at)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def save_sync_token(self, kind: str, target_resource: str, token: str | None) -> None:
        """Create the row if needed (external_id NULL) and store the Calendar sync token."""
        _check_kind(kind)
        now = self.now()
        stmt = pg_insert(WS).values(
            id=uuid.uuid4(),
            kind=kind,
            target_resource=target_resource,
            sync_token=token,
            active=True,
            created_at=now,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[WS.kind, WS.target_resource],
            set_={"sync_token": stmt.excluded.sync_token, "updated_at": now},
        )
        await self.session.execute(stmt)

    async def record_message_number(self, external_id: str, number: int) -> bool:
        """Atomic monotonic replay guard: ``UPDATE ... SET last_message_number = :n WHERE
        external_id = :id AND (last IS NULL OR last < :n)``. False for replays / out-of-order
        numbers AND for unknown channels (callers should reject those anyway)."""
        stmt = (
            update(WS)
            .where(
                WS.external_id == external_id,
                or_(WS.last_message_number.is_(None), WS.last_message_number < number),
            )
            .values(last_message_number=number, updated_at=self.now())
            .returning(WS.id)
            .execution_options(synchronize_session="fetch")
        )
        return (await self.session.execute(stmt)).first() is not None

    # ---- extras --------------------------------------------------------------------------
    async def deactivate(self, kind: str, target_resource: str) -> bool:
        stmt = (
            update(WS)
            .where(WS.kind == kind, WS.target_resource == target_resource)
            .values(active=False, updated_at=self.now())
            .returning(WS.id)
            .execution_options(synchronize_session="fetch")
        )
        return (await self.session.execute(stmt)).first() is not None
