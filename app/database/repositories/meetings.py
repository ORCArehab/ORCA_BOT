"""Meeting / meeting-instance / participant repository."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import set_committed_value

from app.core.exceptions import ConcurrencyConflict, NotFoundError
from app.database.models import (
    Meeting,
    MeetingInstance,
    MeetingParticipant,
    MeetingPermissionRow,
)
from app.database.repositories.base import FRESH, SqlAlchemyRepository, clip, lower_or_none
from app.domain.enums import AttendeeResponse, MeetingPermission, MeetingState, Sensitivity
from app.domain.models import CalendarAttendee, CalendarEvent

# Sensitivity only ever goes UP automatically (a renamed "HR - ..." meeting must not silently
# become STANDARD). HR and CLINICAL share a rank: one never replaces the other automatically.
SENSITIVITY_RANK: dict[Sensitivity, int] = {
    Sensitivity.STANDARD: 0,
    Sensitivity.CONFIDENTIAL: 1,
    Sensitivity.HR: 2,
    Sensitivity.CLINICAL: 2,
}


def merge_sensitivity(current: Sensitivity | None, proposed: Sensitivity) -> Sensitivity:
    if current is None:
        return proposed
    current = Sensitivity(current)
    return proposed if SENSITIVITY_RANK[proposed] > SENSITIVITY_RANK[current] else current


def _rank_sql(expr: Any) -> Any:
    return case(*((expr == s.value, r) for s, r in SENSITIVITY_RANK.items()), else_=0)


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower() if "@" in email else ""


class SqlAlchemyMeetingRepository(SqlAlchemyRepository):
    # ------------------------------------------------------------------------------------
    # Calendar upsert
    # ------------------------------------------------------------------------------------
    async def upsert_from_event(
        self,
        event: CalendarEvent,
        *,
        sensitivity: Sensitivity,
        internal_domains: set[str],
        bot_email: str,
    ) -> tuple[MeetingInstance, bool]:
        """Upsert ``meetings`` (by iCalUID) + ``meeting_instances`` (by event id) + participants.

        * Never changes lifecycle ``state`` (callers do that through ``set_state``).
        * Race-safe: INSERT .. ON CONFLICT DO NOTHING, then the row is locked FOR UPDATE.
        * Out-of-order guard: if the stored ``calendar_updated_at`` is newer than
          ``event.updated`` the instance fields/participants are left untouched.
        * Soft-deleted instances (``deleted_at`` set) are never resurrected or updated.
        * Sensitivity is monotonic: an upsert can raise it but never lower it (the title is
          organizer-editable); use ``set_sensitivity`` for a reviewed downgrade.
        * A changed instance gets ``version`` bumped (optimistic lock) via the ORM flush.
        """
        now = self.now()
        organizer = lower_or_none(event.organizer_email)
        meeting_id = await self._upsert_meeting(event, organizer, sensitivity, now)

        new_id = uuid.uuid4()
        values = self._instance_values(event, organizer, sensitivity)
        ins = (
            pg_insert(MeetingInstance)
            .values(
                id=new_id,
                meeting_id=meeting_id,
                calendar_event_id=event.event_id,
                state=MeetingState.DISCOVERED,
                version=1,
                created_at=now,
                updated_at=now,
                **values,
            )
            .on_conflict_do_nothing(index_elements=[MeetingInstance.calendar_event_id])
            .returning(MeetingInstance.id)
        )
        created = (await self.session.execute(ins)).scalar_one_or_none() is not None

        instance = (
            await self.session.scalars(
                select(MeetingInstance)
                .where(MeetingInstance.calendar_event_id == event.event_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()

        if instance.deleted_at is not None:
            return instance, False

        stale = (
            not created
            and instance.calendar_updated_at is not None
            and event.updated is not None
            and event.updated < instance.calendar_updated_at
        )
        if not created and not stale:
            if instance.meeting_id != meeting_id:
                instance.meeting_id = meeting_id
            if values["meet_space_name"] is None and values["meeting_code"] == (
                instance.meeting_code
            ):
                # Space resolved earlier via the Meet API; the calendar payload lacks it.
                values["meet_space_name"] = instance.meet_space_name
            values["sensitivity"] = merge_sensitivity(instance.sensitivity, sensitivity)
            changed = False
            for key, value in values.items():
                if getattr(instance, key) != value:
                    setattr(instance, key, value)
                    changed = True
            if changed:
                instance.updated_at = now  # injected clock, not wall time
        if created or not stale:
            await self._sync_participants(
                instance.id, event, organizer, {d.lower() for d in internal_domains},
                bot_email.lower(),
            )
        await self._flush()
        return instance, created

    async def _upsert_meeting(
        self, event: CalendarEvent, organizer: str | None, sensitivity: Sensitivity,
        now: datetime,
    ) -> UUID:
        stmt = pg_insert(Meeting).values(
            id=uuid.uuid4(),
            ical_uid=event.ical_uid,
            recurring_event_id=event.recurring_event_id,
            title=clip(event.summary, 1024),
            organizer_email=organizer,
            is_recurring=event.recurring_event_id is not None,
            sensitivity=sensitivity,
            created_at=now,
            updated_at=now,
        )
        excluded = stmt.excluded
        upsert = stmt.on_conflict_do_update(
            index_elements=[Meeting.ical_uid],
            set_={
                "recurring_event_id": func.coalesce(
                    excluded.recurring_event_id, Meeting.recurring_event_id
                ),
                # Series title follows non-instance events; instance exceptions don't rename it.
                "title": case(
                    (excluded.recurring_event_id.is_(None), excluded.title),
                    else_=func.coalesce(Meeting.title, excluded.title),
                ),
                "organizer_email": func.coalesce(excluded.organizer_email, Meeting.organizer_email),
                "is_recurring": Meeting.is_recurring | excluded.is_recurring,
                "sensitivity": case(
                    (
                        _rank_sql(excluded.sensitivity) > _rank_sql(Meeting.sensitivity),
                        excluded.sensitivity,
                    ),
                    else_=Meeting.sensitivity,
                ),
                "updated_at": now,
            },
        ).returning(Meeting.id)
        meeting_id: UUID = (await self.session.execute(upsert)).scalar_one()
        return meeting_id

    @staticmethod
    def _instance_values(event: CalendarEvent, organizer: str | None,
                         sensitivity: Sensitivity) -> dict[str, Any]:
        return {
            "original_start_time": event.original_start_time,
            "title": clip(event.summary, 1024),
            "organizer_email": organizer,
            "start_time": event.start,
            "end_time": event.end,
            "calendar_sequence": event.sequence,
            "calendar_updated_at": event.updated,
            "meet_space_name": event.meet_space_name,
            "meeting_code": event.meeting_code,
            "meet_uri": event.meet_uri,
            "sensitivity": sensitivity,
            "is_synthetic": event.is_synthetic,
        }

    async def _sync_participants(
        self, instance_id: UUID, event: CalendarEvent, organizer: str | None,
        internal_domains: set[str], bot_email: str,
    ) -> None:
        desired: dict[str, dict[str, Any]] = {}
        for att in event.attendees:
            if att.resource:
                continue  # rooms / equipment are not people
            email = att.email.strip().lower()
            if not email:
                continue
            desired[email] = {
                "display_name": clip(att.display_name, 255),
                "response_status": att.response_status.value,
                "is_organizer": att.organizer or email == organizer,
                "is_internal": email_domain(email) in internal_domains,
                "is_bot": att.is_self or email == bot_email,
            }
        if organizer and organizer not in desired:
            # Organizer is not always listed as an attendee; keep them for authorization.
            desired[organizer] = {
                "display_name": None,
                "response_status": None,
                "is_organizer": True,
                "is_internal": email_domain(organizer) in internal_domains,
                "is_bot": organizer == bot_email,
            }

        existing = {
            p.email: p
            for p in (
                await self.session.scalars(
                    select(MeetingParticipant).where(
                        MeetingParticipant.meeting_instance_id == instance_id
                    ),
                    execution_options=FRESH,
                )
            ).all()
        }
        for email, row in existing.items():
            if email not in desired:
                await self.session.delete(row)
        for email, attrs in desired.items():
            row_or_none = existing.get(email)
            if row_or_none is None:
                self.session.add(
                    MeetingParticipant(meeting_instance_id=instance_id, email=email, **attrs)
                )
            else:
                for key, value in attrs.items():
                    if getattr(row_or_none, key) != value:
                        setattr(row_or_none, key, value)

    # ------------------------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------------------------
    async def get_instance(self, instance_id: UUID, *, for_update: bool = False
                           ) -> MeetingInstance | None:
        stmt = (
            select(MeetingInstance)
            .where(MeetingInstance.id == instance_id)
            .execution_options(populate_existing=True)
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def get_instance_by_event_id(self, calendar_event_id: str) -> MeetingInstance | None:
        stmt = (
            select(MeetingInstance)
            .where(MeetingInstance.calendar_event_id == calendar_event_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def get_instance_by_conference_record(self, conference_record_name: str
                                                ) -> MeetingInstance | None:
        stmt = select(MeetingInstance).where(
            MeetingInstance.conference_record_name == conference_record_name
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).one_or_none()

    async def find_instances_for_space(self, space_name: str, *, around: datetime,
                                       tolerance_minutes: int = 120
                                       ) -> Sequence[MeetingInstance]:
        """Live instances on ``space_name`` whose [start - tol, end + tol] window contains
        ``around``; closest scheduled start first."""
        tol = timedelta(minutes=tolerance_minutes)
        end_expr = func.coalesce(MeetingInstance.end_time, MeetingInstance.start_time)
        stmt = (
            select(MeetingInstance)
            .where(
                MeetingInstance.meet_space_name == space_name,
                MeetingInstance.deleted_at.is_(None),
                MeetingInstance.start_time.is_not(None),
                MeetingInstance.start_time - tol <= around,
                end_expr + tol >= around,
            )
            .order_by(
                func.abs(func.extract("epoch", MeetingInstance.start_time - around)),
                MeetingInstance.id,
            )
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def list_in_states(self, states: Sequence[MeetingState], *,
                             updated_before: datetime | None = None,
                             limit: int = 100) -> Sequence[MeetingInstance]:
        conds: list[ColumnElement[bool]] = [
            MeetingInstance.state.in_(list(states)),
            MeetingInstance.deleted_at.is_(None),
        ]
        if updated_before is not None:
            conds.append(MeetingInstance.updated_at < updated_before)
        stmt = (
            select(MeetingInstance)
            .where(and_(*conds))
            .order_by(MeetingInstance.updated_at, MeetingInstance.id)
            .limit(limit)
        )
        return (await self.session.scalars(stmt, execution_options=FRESH)).all()

    async def list_participants(self, instance_id: UUID) -> Sequence[CalendarAttendee]:
        rows = (
            await self.session.scalars(
                select(MeetingParticipant)
                .where(MeetingParticipant.meeting_instance_id == instance_id)
                .order_by(MeetingParticipant.is_organizer.desc(), MeetingParticipant.email),
                execution_options=FRESH,
            )
        ).all()
        out: list[CalendarAttendee] = []
        for p in rows:
            try:
                response = AttendeeResponse(p.response_status or "needsAction")
            except ValueError:
                response = AttendeeResponse.NEEDS_ACTION
            out.append(
                CalendarAttendee(
                    email=p.email,
                    display_name=p.display_name,
                    response_status=response,
                    organizer=p.is_organizer,
                    is_self=p.is_bot,
                )
            )
        return out

    async def list_explicit_permissions(self, instance_id: UUID, email: str
                                        ) -> frozenset[MeetingPermission]:
        rows = await self.session.scalars(
            select(MeetingPermissionRow.permission).where(
                MeetingPermissionRow.meeting_instance_id == instance_id,
                MeetingPermissionRow.principal_email == email.strip().lower(),
                MeetingPermissionRow.revoked_at.is_(None),
            )
        )
        return frozenset(rows.all())

    # ------------------------------------------------------------------------------------
    # Writes (optimistic locking)
    # ------------------------------------------------------------------------------------
    async def set_state(self, instance: MeetingInstance, state: MeetingState, *,
                        reason: str | None = None, skip_reason: str | None = None) -> None:
        """``UPDATE ... SET state, version = version + 1 WHERE id = :id AND version = :seen``.

        Zero rows => another writer changed the instance since it was read =>
        ``ConcurrencyConflict``. Works for instances attached to this UoW's session or
        detached ones (e.g. read in an earlier UoW); the passed object is updated in place.
        """
        if instance in self.session:
            await self._flush()  # pending attribute edits must not race our version check
        expected = instance.version
        now = self.now()
        state_reason = clip(reason, 255)
        skip = clip(skip_reason, 64)
        stmt = (
            update(MeetingInstance)
            .where(MeetingInstance.id == instance.id, MeetingInstance.version == expected)
            .values(
                state=state,
                state_reason=state_reason,
                skip_reason=skip,
                version=MeetingInstance.version + 1,
                updated_at=now,
            )
            .returning(MeetingInstance.version)
            .execution_options(synchronize_session=False)
        )
        new_version = (await self.session.execute(stmt)).scalar_one_or_none()
        if new_version is None:
            raise ConcurrencyConflict(
                f"meeting instance {instance.id} changed concurrently (expected v{expected})"
            )
        for key, value in (
            ("state", state),
            ("state_reason", state_reason),
            ("skip_reason", skip),
            ("version", new_version),
            ("updated_at", now),
        ):
            set_committed_value(instance, key, value)

    async def set_sensitivity(self, instance: MeetingInstance, sensitivity: Sensitivity
                              ) -> None:
        """Explicit (e.g. admin-reviewed) sensitivity change, which MAY lower it. Calendar
        upserts never lower sensitivity. Optimistic lock like ``set_state``; the caller audits."""
        if instance in self.session:
            await self._flush()
        expected = instance.version
        now = self.now()
        stmt = (
            update(MeetingInstance)
            .where(MeetingInstance.id == instance.id, MeetingInstance.version == expected)
            .values(sensitivity=sensitivity, version=MeetingInstance.version + 1, updated_at=now)
            .returning(MeetingInstance.version)
            .execution_options(synchronize_session=False)
        )
        new_version = (await self.session.execute(stmt)).scalar_one_or_none()
        if new_version is None:
            raise ConcurrencyConflict(f"meeting instance {instance.id} changed concurrently")
        set_committed_value(instance, "sensitivity", sensitivity)
        set_committed_value(instance, "version", new_version)
        set_committed_value(instance, "updated_at", now)

    async def bind_conference_record(self, instance: MeetingInstance,
                                     conference_record_name: str) -> bool:
        """Associate a conference record with this instance (optimistic lock).

        Returns False (no change) if the record is already bound to ANOTHER instance
        (``conference_record_name`` is UNIQUE). Raises ConcurrencyConflict on version races.
        """
        if instance.conference_record_name == conference_record_name:
            return True
        if instance in self.session:
            await self._flush()
        expected = instance.version
        now = self.now()
        stmt = (
            update(MeetingInstance)
            .where(MeetingInstance.id == instance.id, MeetingInstance.version == expected)
            .values(
                conference_record_name=conference_record_name,
                version=MeetingInstance.version + 1,
                updated_at=now,
            )
            .returning(MeetingInstance.version)
            .execution_options(synchronize_session=False)
        )
        try:
            async with self.session.begin_nested():
                new_version = (await self.session.execute(stmt)).scalar_one_or_none()
        except IntegrityError:
            return False
        if new_version is None:
            raise ConcurrencyConflict(f"meeting instance {instance.id} changed concurrently")
        set_committed_value(instance, "conference_record_name", conference_record_name)
        set_committed_value(instance, "version", new_version)
        set_committed_value(instance, "updated_at", now)
        return True

    async def grant_permission(self, instance_id: UUID, email: str,
                               permission: MeetingPermission, *, granted_by: str) -> None:
        now = self.now()
        stmt = pg_insert(MeetingPermissionRow).values(
            id=uuid.uuid4(),
            meeting_instance_id=instance_id,
            principal_email=email.strip().lower(),
            permission=permission,
            granted_by=granted_by.strip().lower(),
            created_at=now,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                MeetingPermissionRow.meeting_instance_id,
                MeetingPermissionRow.principal_email,
                MeetingPermissionRow.permission,
            ],
            set_={"revoked_at": None, "granted_by": stmt.excluded.granted_by, "updated_at": now},
        )
        try:
            await self.session.execute(stmt)
        except IntegrityError as exc:
            raise NotFoundError(f"meeting instance {instance_id} not found") from exc

    async def revoke_permission(self, instance_id: UUID, email: str,
                                permission: MeetingPermission) -> bool:
        now = self.now()
        stmt = (
            update(MeetingPermissionRow)
            .where(
                MeetingPermissionRow.meeting_instance_id == instance_id,
                MeetingPermissionRow.principal_email == email.strip().lower(),
                MeetingPermissionRow.permission == permission,
                MeetingPermissionRow.revoked_at.is_(None),
            )
            .values(revoked_at=now, updated_at=now)
            .returning(MeetingPermissionRow.id)
            .execution_options(synchronize_session=False)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def delete_participants(self, instance_id: UUID) -> int:
        stmt = (
            delete(MeetingParticipant)
            .where(MeetingParticipant.meeting_instance_id == instance_id)
            .returning(MeetingParticipant.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self.session.execute(stmt)).all())
