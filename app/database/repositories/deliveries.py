"""Notification delivery repository (dedupe + CAS claim + retry tracking)."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.exceptions import NotFoundError
from app.database.models import DELIVERY_KINDS, NotificationDelivery
from app.database.repositories.base import FRESH, SqlAlchemyRepository, clip
from app.domain.enums import DeliveryChannel, DeliveryStatus

FINAL_DELIVERY_STATUSES = frozenset(
    {DeliveryStatus.SENT, DeliveryStatus.SUPPRESSED, DeliveryStatus.ABANDONED}
)
_OPEN = (DeliveryStatus.PENDING, DeliveryStatus.SENDING, DeliveryStatus.FAILED)


def normalize_recipient(channel: DeliveryChannel, recipient: str) -> str:
    """Emails are case-insensitive -> lower-cased; Chat space names are kept verbatim."""
    recipient = recipient.strip()
    return recipient.lower() if channel == DeliveryChannel.EMAIL else recipient


def delivery_idempotency_key(instance_id: UUID, kind: str, summary_id: UUID | None,
                             channel: DeliveryChannel, recipient: str) -> str:
    """sha256(f"{instance_id}:{kind}:{summary_id or '-'}:{channel}:{recipient}") hex, with the
    recipient normalised by ``normalize_recipient`` (ports.DeliveryRepository docstring)."""
    raw = (
        f"{instance_id}:{kind}:{summary_id or '-'}:{channel.value}:"
        f"{normalize_recipient(channel, recipient)}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SqlAlchemyDeliveryRepository(SqlAlchemyRepository):
    async def get_or_create(self, summary_id: UUID | None, instance_id: UUID,
                            channel: DeliveryChannel, recipient: str, *,
                            kind: str = "SUMMARY") -> NotificationDelivery:
        if kind not in DELIVERY_KINDS:
            raise ValueError(f"unknown delivery kind {kind!r}")
        if kind == "SUMMARY" and summary_id is None:
            raise ValueError("SUMMARY deliveries require summary_id")
        normalized = normalize_recipient(channel, recipient)
        key = delivery_idempotency_key(instance_id, kind, summary_id, channel, normalized)
        now = self.now()
        stmt = (
            pg_insert(NotificationDelivery)
            .values(
                id=uuid.uuid4(),
                kind=kind,
                summary_id=summary_id,
                meeting_instance_id=instance_id,
                channel=channel,
                recipient=normalized,
                status=DeliveryStatus.PENDING,
                idempotency_key=key,
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[NotificationDelivery.idempotency_key])
            .returning(NotificationDelivery)
        )
        row = (
            await self.session.scalars(stmt, execution_options={"populate_existing": True})
        ).one_or_none()
        if row is not None:
            return row
        return (
            await self.session.scalars(
                select(NotificationDelivery)
                .where(NotificationDelivery.idempotency_key == key)
                .execution_options(populate_existing=True)
            )
        ).one()

    async def claim_for_send(self, delivery_id: UUID) -> NotificationDelivery | None:
        """Atomic CAS: PENDING, or FAILED whose next_attempt_at is due -> SENDING
        (attempts += 1). Returns None when SENDING/SENT/SUPPRESSED/ABANDONED or not yet due."""
        now = self.now()
        stmt = (
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id == delivery_id,
                or_(
                    NotificationDelivery.status == DeliveryStatus.PENDING,
                    and_(
                        NotificationDelivery.status == DeliveryStatus.FAILED,
                        or_(
                            NotificationDelivery.next_attempt_at.is_(None),
                            NotificationDelivery.next_attempt_at <= now,
                        ),
                    ),
                ),
            )
            .values(
                status=DeliveryStatus.SENDING,
                attempts=NotificationDelivery.attempts + 1,
                updated_at=now,
            )
            .returning(NotificationDelivery)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def _transition(self, delivery_id: UUID, values: dict[str, Any]) -> None:
        """Apply ``values`` only while the row is still open (never rewrites a final row)."""
        stmt = (
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id == delivery_id,
                NotificationDelivery.status.in_(_OPEN),
            )
            .values(updated_at=self.now(), **values)
            .returning(NotificationDelivery.id)
            .execution_options(synchronize_session="fetch")
        )
        if (await self.session.execute(stmt)).first() is not None:
            return
        exists = (
            await self.session.execute(
                select(NotificationDelivery.id).where(NotificationDelivery.id == delivery_id)
            )
        ).first()
        if exists is None:
            raise NotFoundError(f"delivery {delivery_id} not found")
        # Already final: repeated mark_* calls are idempotent no-ops.

    async def mark_sent(self, delivery_id: UUID, provider_message_id: str | None) -> None:
        await self._transition(
            delivery_id,
            {
                "status": DeliveryStatus.SENT,
                "provider_message_id": clip(provider_message_id, 255),
                "sent_at": self.now(),
                "last_error": None,
                "next_attempt_at": None,
            },
        )

    async def mark_failed(self, delivery_id: UUID, error: str, *,
                          next_attempt_at: datetime | None) -> None:
        """next_attempt_at=None => ABANDONED (retries exhausted / permanent); else FAILED."""
        status = DeliveryStatus.FAILED if next_attempt_at is not None else DeliveryStatus.ABANDONED
        await self._transition(
            delivery_id,
            {"status": status, "last_error": clip(error, 1024), "next_attempt_at": next_attempt_at},
        )

    async def mark_suppressed(self, delivery_id: UUID, reason: str) -> None:
        await self._transition(
            delivery_id,
            {
                "status": DeliveryStatus.SUPPRESSED,
                "status_reason": clip(reason, 255),
                "next_attempt_at": None,
            },
        )

    async def list_for_summary(self, summary_id: UUID) -> Sequence[NotificationDelivery]:
        stmt = (
            select(NotificationDelivery)
            .where(NotificationDelivery.summary_id == summary_id)
            .order_by(NotificationDelivery.created_at, NotificationDelivery.id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    # ---- extras (reconciliation helpers) -------------------------------------------------
    async def get(self, delivery_id: UUID) -> NotificationDelivery | None:
        stmt = (
            select(NotificationDelivery)
            .where(NotificationDelivery.id == delivery_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def list_for_instance(self, instance_id: UUID, *, kind: str | None = None
                                ) -> Sequence[NotificationDelivery]:
        stmt = select(NotificationDelivery).where(
            NotificationDelivery.meeting_instance_id == instance_id
        )
        if kind is not None:
            stmt = stmt.where(NotificationDelivery.kind == kind)
        stmt = stmt.order_by(NotificationDelivery.created_at, NotificationDelivery.id)
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def list_retry_due(self, *, limit: int = 100) -> Sequence[NotificationDelivery]:
        now = self.now()
        stmt = (
            select(NotificationDelivery)
            .where(
                NotificationDelivery.status == DeliveryStatus.FAILED,
                or_(
                    NotificationDelivery.next_attempt_at.is_(None),
                    NotificationDelivery.next_attempt_at <= now,
                ),
            )
            .order_by(NotificationDelivery.next_attempt_at)
            .limit(limit)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def list_stuck_sending(self, *, older_than: datetime, limit: int = 100
                                 ) -> Sequence[NotificationDelivery]:
        """SENDING rows not updated since ``older_than``: outcome unknown (ARCHITECTURE §6).
        Chat may be resent (deterministic requestId); email must go to operator review."""
        stmt = (
            select(NotificationDelivery)
            .where(
                NotificationDelivery.status == DeliveryStatus.SENDING,
                NotificationDelivery.updated_at < older_than,
            )
            .order_by(NotificationDelivery.updated_at)
            .limit(limit)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()
