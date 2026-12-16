"""MeetingRepository integration tests (orca_test_a3)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from a3_db_helpers import EVENTS, upsert
from sqlalchemy import func, select

from app.core.clock import FrozenClock
from app.core.exceptions import ConcurrencyConflict
from app.database.models import Meeting, MeetingInstance
from app.domain.enums import AttendeeResponse, MeetingPermission, MeetingState, Sensitivity
from tests.fixtures.synthetic import BOT_EMAIL, ORG_DOMAIN, load_conference_records

pytestmark = pytest.mark.integration


async def test_upsert_creates_meeting_instance_and_participants(uow_factory):
    inst, created = await upsert(uow_factory, "single")
    assert created is True
    assert inst.state == MeetingState.DISCOVERED
    assert inst.version == 1
    assert inst.meet_space_name == "spaces/SYNTHSINGLE01"
    assert inst.is_synthetic is True
    async with uow_factory() as uow:
        people = {p.email: p for p in await uow.meetings.list_participants(inst.id)}
    # room resource skipped; bot flagged; organizer first
    assert set(people) == {"alex.rivera@orcarehab.com", "jordan.lee@orcarehab.com", BOT_EMAIL}
    assert people[BOT_EMAIL].is_self is True
    assert people["alex.rivera@orcarehab.com"].organizer is True
    assert people["jordan.lee@orcarehab.com"].response_status == AttendeeResponse.ACCEPTED


async def test_upsert_is_idempotent(uow_factory):
    first, c1 = await upsert(uow_factory, "single")
    second, c2 = await upsert(uow_factory, "single")
    assert (c1, c2) == (True, False)
    assert first.id == second.id
    assert second.version == 1  # nothing changed => no UPDATE, no version bump


async def test_recurring_instances_share_one_meeting_and_space(uow_factory):
    ids = [(await upsert(uow_factory, k))[0].id for k in ("recurring_1", "recurring_2",
                                                         "recurring_3")]
    assert len(set(ids)) == 3
    crs = load_conference_records()
    async with uow_factory() as uow:
        n = (await uow.session.execute(select(func.count()).select_from(Meeting))).scalar_one()
        series = (await uow.session.scalars(select(Meeting))).one()
        found = await uow.meetings.find_instances_for_space(
            "spaces/SYNTHOPS0001", around=crs["recurring_2"].start_time
        )
    assert n == 1
    assert series.is_recurring is True
    assert series.recurring_event_id == "synth_rec_ops"
    # Only the 14 Dec instance is within the default 120 min window around its conference.
    assert [i.id for i in found] == [ids[1]]


async def test_find_instances_wide_tolerance_orders_by_distance(uow_factory):
    for k in ("recurring_1", "recurring_2", "recurring_3"):
        await upsert(uow_factory, k)
    async with uow_factory() as uow:
        found = await uow.meetings.find_instances_for_space(
            "spaces/SYNTHOPS0001", around=EVENTS["recurring_2"].start + timedelta(hours=1),
            tolerance_minutes=60 * 24 * 8,
        )
    assert next(i.calendar_event_id for i in found) == EVENTS["recurring_2"].event_id
    assert len(found) == 3


async def test_reschedule_updates_times_participants_and_version(uow_factory):
    before, _ = await upsert(uow_factory, "rescheduled_before")
    after, created = await upsert(uow_factory, "rescheduled_after")
    assert created is False
    assert after.id == before.id
    assert after.start_time == EVENTS["rescheduled_after"].start
    assert after.calendar_sequence == 1
    assert after.version == 2
    async with uow_factory() as uow:
        emails = {p.email for p in await uow.meetings.list_participants(after.id)}
    assert "sam.patel@orcarehab.com" in emails


async def test_out_of_order_calendar_update_is_ignored(uow_factory):
    await upsert(uow_factory, "rescheduled_after")
    stale, _ = await upsert(uow_factory, "rescheduled_before")
    assert stale.start_time == EVENTS["rescheduled_after"].start
    assert stale.title == "Vendor Contract Review (moved)"


async def test_meet_space_kept_when_calendar_payload_lacks_it(uow_factory):
    await upsert(uow_factory, "single")
    ev = EVENTS["single"].model_copy(update={"meet_space_name": None,
                                             "updated": EVENTS["single"].updated
                                             + timedelta(minutes=5)})
    async with uow_factory() as uow:
        inst, _ = await uow.meetings.upsert_from_event(
            ev, sensitivity=Sensitivity.STANDARD, internal_domains={ORG_DOMAIN},
            bot_email=BOT_EMAIL)
        await uow.commit()
    assert inst.meet_space_name == "spaces/SYNTHSINGLE01"


async def test_external_organizer_and_participant_flags(uow_factory):
    ext_org, _ = await upsert(uow_factory, "external_organizer")
    ext_part, _ = await upsert(uow_factory, "external_participant")
    async with uow_factory() as uow:
        rows = (await uow.session.execute(
            select(MeetingInstance.organizer_email).where(MeetingInstance.id == ext_org.id)
        )).scalar_one()
        from app.database.models import MeetingParticipant
        parts = {p.email: p for p in (await uow.session.scalars(select(MeetingParticipant))).all()}
    assert rows == "pat.morgan@example.com"
    assert parts["pat.morgan@example.com"].is_internal is False
    assert parts["pat.morgan@example.com"].is_organizer is True
    assert parts["casey.kim@example.com"].is_internal is False
    assert parts["taylor.brooks@orcarehab.com"].is_internal is True
    assert parts[BOT_EMAIL].is_bot is True
    assert ext_part.organizer_email == "taylor.brooks@orcarehab.com"


async def test_hr_sensitivity_persisted(uow_factory):
    inst, _ = await upsert(uow_factory, "hr_sensitive", Sensitivity.HR)
    assert inst.sensitivity == Sensitivity.HR


async def test_set_state_increments_version_and_detects_stale(uow_factory):
    inst, _ = await upsert(uow_factory, "single")
    stale_copy_version = inst.version
    async with uow_factory() as uow:
        live = await uow.meetings.get_instance(inst.id, for_update=True)
        await uow.meetings.set_state(live, MeetingState.INVITED, reason="invitation seen")
        await uow.commit()
        assert live.version == 2
        assert live.state == MeetingState.INVITED
    # `inst` is a detached object still at version 1 -> conflict
    assert inst.version == stale_copy_version == 1
    async with uow_factory() as uow:
        with pytest.raises(ConcurrencyConflict):
            await uow.meetings.set_state(inst, MeetingState.SKIPPED, skip_reason="POLICY_DENIED")
    async with uow_factory() as uow:
        fresh = await uow.meetings.get_instance_by_event_id(EVENTS["single"].event_id)
        assert fresh.state == MeetingState.INVITED
        assert fresh.state_reason == "invitation seen"
        # detached-but-current object works too
    async with uow_factory() as uow:
        await uow.meetings.set_state(fresh, MeetingState.SKIPPED, skip_reason="POLICY_DENIED")
        await uow.commit()
    assert fresh.version == 3
    assert fresh.skip_reason == "POLICY_DENIED"


async def test_set_state_flushes_pending_attribute_edits_first(uow_factory):
    inst, _ = await upsert(uow_factory, "single")
    async with uow_factory() as uow:
        live = await uow.meetings.get_instance(inst.id)
        live.transcript_deadline_at = live.end_time + timedelta(hours=24)
        await uow.meetings.set_state(live, MeetingState.INVITED)
        await uow.commit()
    async with uow_factory() as uow:
        again = await uow.meetings.get_instance(inst.id)
    assert again.version == 3  # ORM flush (+1) then state change (+1)
    assert again.transcript_deadline_at is not None


async def test_list_in_states(uow_factory, clock: FrozenClock):
    a, _ = await upsert(uow_factory, "single")
    b, _ = await upsert(uow_factory, "hr_sensitive")
    async with uow_factory() as uow:
        await uow.meetings.set_state(a, MeetingState.INVITED)
        await uow.commit()
    clock.advance(hours=2)
    async with uow_factory() as uow:
        await uow.meetings.set_state(b, MeetingState.INVITED)
        await uow.commit()
        all_invited = await uow.meetings.list_in_states([MeetingState.INVITED])
        old = await uow.meetings.list_in_states(
            [MeetingState.INVITED], updated_before=clock.now() - timedelta(hours=1))
    assert {i.id for i in all_invited} == {a.id, b.id}
    assert [i.id for i in old] == [a.id]


async def test_permissions_and_conference_binding(uow_factory):
    a, _ = await upsert(uow_factory, "recurring_1")
    b, _ = await upsert(uow_factory, "recurring_2")
    async with uow_factory() as uow:
        await uow.meeting_repo.grant_permission(
            a.id, "Riley.Chen@orcarehab.com", MeetingPermission.VIEW_SUMMARY,
            granted_by="alex.rivera@orcarehab.com")
        await uow.meeting_repo.grant_permission(
            a.id, "riley.chen@orcarehab.com", MeetingPermission.VIEW_TRANSCRIPT,
            granted_by="alex.rivera@orcarehab.com")
        assert await uow.meeting_repo.revoke_permission(
            a.id, "riley.chen@orcarehab.com", MeetingPermission.VIEW_TRANSCRIPT)
        perms = await uow.meetings.list_explicit_permissions(a.id, "RILEY.CHEN@orcarehab.com")
        assert perms == frozenset({MeetingPermission.VIEW_SUMMARY})
        ia = await uow.meetings.get_instance(a.id)
        ib = await uow.meetings.get_instance(b.id)
        assert await uow.meeting_repo.bind_conference_record(ia, "conferenceRecords/synth-cr-ops-1")
        assert await uow.meeting_repo.bind_conference_record(ia, "conferenceRecords/synth-cr-ops-1")
        # same record cannot be bound to a second instance; transaction stays usable
        assert not await uow.meeting_repo.bind_conference_record(
            ib, "conferenceRecords/synth-cr-ops-1")
        await uow.commit()
    async with uow_factory() as uow:
        got = await uow.meeting_repo.get_instance_by_conference_record(
            "conferenceRecords/synth-cr-ops-1")
    assert got.id == a.id
    assert got.version == 2


async def test_sensitivity_is_monotonic(uow_factory):
    from app.database.models import Meeting

    await upsert(uow_factory, "hr_sensitive", Sensitivity.HR)
    renamed = EVENTS["hr_sensitive"].model_copy(update={
        "summary": "Quick sync", "updated": EVENTS["hr_sensitive"].updated + timedelta(hours=1)})
    async with uow_factory() as uow:
        inst, _ = await uow.meetings.upsert_from_event(
            renamed, sensitivity=Sensitivity.STANDARD, internal_domains={ORG_DOMAIN},
            bot_email=BOT_EMAIL)
        await uow.commit()
        series = (await uow.session.scalars(select(Meeting))).one()
    assert inst.title == "Quick sync"  # title follows the calendar ...
    assert inst.sensitivity == Sensitivity.HR  # ... sensitivity is never lowered
    assert series.sensitivity == Sensitivity.HR
    async with uow_factory() as uow:  # CLINICAL shares HR's rank: not swapped automatically
        inst, _ = await uow.meetings.upsert_from_event(
            renamed.model_copy(update={"updated": renamed.updated + timedelta(hours=1)}),
            sensitivity=Sensitivity.CLINICAL, internal_domains={ORG_DOMAIN}, bot_email=BOT_EMAIL)
        await uow.commit()
    assert inst.sensitivity == Sensitivity.HR
    async with uow_factory() as uow:  # explicit, reviewed override may lower it
        await uow.meeting_repo.set_sensitivity(inst, Sensitivity.STANDARD)
        await uow.commit()
    assert inst.sensitivity == Sensitivity.STANDARD


async def test_sensitivity_can_be_raised(uow_factory):
    from app.database.models import Meeting

    await upsert(uow_factory, "single", Sensitivity.STANDARD)
    raised = EVENTS["single"].model_copy(update={
        "summary": "Q1 Planning - compensation",
        "updated": EVENTS["single"].updated + timedelta(hours=1)})
    async with uow_factory() as uow:
        inst, _ = await uow.meetings.upsert_from_event(
            raised, sensitivity=Sensitivity.CONFIDENTIAL, internal_domains={ORG_DOMAIN},
            bot_email=BOT_EMAIL)
        await uow.commit()
        series = (await uow.session.scalars(select(Meeting))).one()
    assert inst.sensitivity == Sensitivity.CONFIDENTIAL
    assert series.sensitivity == Sensitivity.CONFIDENTIAL
