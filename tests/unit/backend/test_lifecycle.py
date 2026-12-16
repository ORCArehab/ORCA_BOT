from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app.core.exceptions import ConcurrencyConflict, InvalidStateTransition
from app.database.models import MeetingInstance
from app.domain.enums import MeetingState
from app.meetings.common import select_instance_for_conference
from app.meetings.lifecycle_service import MeetingLifecycle, commit
from tests.unit.backend.conftest import T0, Env, make_event


def _inst(event_id: str, start_offset_h: float, *, conf: str | None = None) -> MeetingInstance:
    start = T0 + timedelta(hours=start_offset_h)
    return MeetingInstance(id=uuid.uuid4(), calendar_event_id=event_id, start_time=start,
                           end_time=start + timedelta(hours=1), deleted_at=None,
                           conference_record_name=conf)


def test_window_selects_closest_instance_and_respects_tolerance() -> None:
    a, b = _inst("a", 0), _inst("b", 24 * 7)  # weekly recurring, same space
    assert select_instance_for_conference([a, b], T0 + timedelta(minutes=5)) is a
    assert select_instance_for_conference([a, b], T0 + timedelta(days=7, minutes=-20)) is b
    # 31 minutes early: outside window
    assert select_instance_for_conference([a, b], T0 - timedelta(minutes=31)) is None
    # within end + 60 minutes
    assert select_instance_for_conference([a], T0 + timedelta(hours=1, minutes=59)) is a
    assert select_instance_for_conference([a], T0 + timedelta(hours=2, minutes=1)) is None


async def _create_instance(env: Env) -> uuid.UUID:
    async with env.container.uow_factory() as uow:
        inst, created = await uow.meetings.upsert_from_event(
            make_event(), sensitivity="STANDARD",  # type: ignore[arg-type]
            internal_domains={"orcarehab.com"}, bot_email="orcabot@orcarehab.com")
        await uow.commit()
    assert created
    return inst.id


async def test_transition_validates_audits_and_is_idempotent(env: Env) -> None:
    iid = await _create_instance(env)
    lc = MeetingLifecycle(env.clock)
    async with env.container.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid)
        assert inst is not None
        assert await lc.transition(uow, inst, MeetingState.INVITED)
        assert not await lc.transition(uow, inst, MeetingState.INVITED)  # no-op
        with pytest.raises(InvalidStateTransition):
            await lc.transition(uow, inst, MeetingState.COMPLETED)
        await commit(uow)
    assert env.store.instance(iid)["state"] == MeetingState.INVITED
    assert env.store.instance(iid)["version"] == 2
    assert env.store.audit_actions(iid) == ["MEETING_STATE_CHANGED"]


async def test_optimistic_concurrency_conflict(env: Env) -> None:
    iid = await _create_instance(env)
    lc = MeetingLifecycle(env.clock)
    uow_a = env.container.uow_factory()
    uow_b = env.container.uow_factory()
    a = await uow_a.meetings.get_instance(iid)
    b = await uow_b.meetings.get_instance(iid)
    assert a is not None
    assert b is not None
    await lc.transition(uow_a, a, MeetingState.INVITED)
    await lc.transition(uow_b, b, MeetingState.SKIPPED, skip_reason="POLICY_DENIED")
    await commit(uow_a)
    with pytest.raises(ConcurrencyConflict):
        await commit(uow_b)
    assert env.store.instance(iid)["state"] == MeetingState.INVITED
