"""Lifecycle service: the only place meeting-instance state changes are made.

* Validity: ``app.domain.lifecycle.assert_transition`` (authoritative state machine).
* Concurrency: ``MeetingRepository.set_state`` uses ``meeting_instances.version`` (optimistic
  locking) and raises ``ConcurrencyConflict``; a stale flush at commit (SQLAlchemy
  ``StaleDataError``) is mapped to ``ConcurrencyConflict`` by ``commit``.
* Audit: every transition appends a ``MEETING_STATE_CHANGED`` record in the same transaction.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import ConcurrencyConflict
from app.core.request_context import get_request_id
from app.database.models import MeetingInstance
from app.domain.enums import AuditAction, MeetingState
from app.domain.lifecycle import assert_transition
from app.domain.models import AuditRecord, MeetingInstanceView
from app.domain.ports import Clock, UnitOfWork
from app.meetings.constants import SYSTEM_ACTOR


def state_of(instance: MeetingInstance) -> MeetingState:
    return MeetingState(instance.state)


async def commit(uow: UnitOfWork) -> None:
    """Commit, translating optimistic-lock / uniqueness races into ConcurrencyConflict."""
    try:
        await uow.commit()
    except StaleDataError as exc:
        raise ConcurrencyConflict("meeting instance was modified concurrently") from exc
    except IntegrityError as exc:
        from app.workers.runner import is_unique_violation

        if is_unique_violation(exc):
            raise ConcurrencyConflict("uniqueness conflict with a concurrent writer") from exc
        raise


async def append_audit(uow: UnitOfWork, clock: Clock, action: AuditAction, *,
                       actor: str = SYSTEM_ACTOR, instance_id: UUID | None = None,
                       target: str | None = None, details: dict[str, Any] | None = None) -> None:
    """Append an audit record in the caller's transaction. ``details`` must contain only
    identifiers / codes — never transcript, summary or message content."""
    await uow.audit.append(
        AuditRecord(action=action, actor=actor, meeting_instance_id=instance_id, target=target,
                    details=details or {}, occurred_at=clock.now()),
        request_id=get_request_id(),
    )


class MeetingLifecycle:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    async def transition(self, uow: UnitOfWork, instance: MeetingInstance,
                         target: MeetingState, *, reason: str | None = None,
                         skip_reason: str | None = None, actor: str = SYSTEM_ACTOR) -> bool:
        """Apply ``current -> target``. Same-state is an idempotent no-op (returns False),
        except SCHEDULED->SCHEDULED which records a reschedule."""
        current = state_of(instance)
        if current == target and target != MeetingState.SCHEDULED:
            return False
        assert_transition(current, target)
        await uow.meetings.set_state(instance, target, reason=reason, skip_reason=skip_reason)
        await append_audit(
            uow, self._clock, AuditAction.MEETING_STATE_CHANGED, actor=actor,
            instance_id=instance.id,
            details={"from": str(current), "to": str(target), "reason": reason,
                     "skip_reason": skip_reason},
        )
        return True


def transcript_deadline(instance: MeetingInstance, wait_hours: int, clock: Clock
                        ) -> datetime:
    base = instance.end_time or clock.now()
    return base + timedelta(hours=wait_hours)


def detached_copy(instance: MeetingInstance) -> MeetingInstance:
    """Transient copy of the column values, safe to hand to network-calling services after
    the session is gone (no lazy loads, no accidental flushes)."""
    values = {attr.key: getattr(instance, attr.key)
              for attr in MeetingInstance.__mapper__.column_attrs}
    return MeetingInstance(**values)


def to_view(instance: MeetingInstance) -> MeetingInstanceView:
    return MeetingInstanceView(
        id=instance.id, title=instance.title, state=state_of(instance),
        organizer_email=instance.organizer_email, start=instance.start_time,
        end=instance.end_time, sensitivity=instance.sensitivity,
        skip_reason=instance.skip_reason,
    )
