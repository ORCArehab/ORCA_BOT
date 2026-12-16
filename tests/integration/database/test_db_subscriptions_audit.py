"""SubscriptionRepository + AuditRepository integration tests."""

from __future__ import annotations

from datetime import timedelta

import pytest
from a3_db_helpers import upsert

from app.core.clock import FrozenClock
from app.domain.enums import AuditAction
from app.domain.models import AuditRecord

pytestmark = pytest.mark.integration


async def test_calendar_watch_lifecycle(uow_factory, clock: FrozenClock):
    async with uow_factory() as uow:
        await uow.subscriptions.save_sync_token("CALENDAR_WATCH", "primary", "sync-1")
        sub = await uow.subscriptions.upsert(
            "CALENDAR_WATCH", "primary", external_id="chan-1", resource_id="res-1",
            expires_at=clock.now() + timedelta(days=6))
        await uow.commit()
    assert sub.sync_token == "sync-1"
    assert sub.external_id == "chan-1"
    assert sub.active
    async with uow_factory() as uow:
        assert await uow.subscriptions.record_message_number("chan-1", 1) is True
        assert await uow.subscriptions.record_message_number("chan-1", 1) is False  # replay
        assert await uow.subscriptions.record_message_number("chan-1", 3) is True
        assert await uow.subscriptions.record_message_number("chan-1", 2) is False  # old
        assert await uow.subscriptions.record_message_number("unknown", 9) is False
        await uow.commit()
        got = await uow.subscriptions.get_by_external_id("chan-1")
        assert got.last_message_number == 3
        # same channel re-upserted keeps the counter
        same = await uow.subscriptions.upsert("CALENDAR_WATCH", "primary", external_id="chan-1",
                                              resource_id="res-1", expires_at=got.expires_at)
        assert same.last_message_number == 3
        # renewal => new channel id => counter reset, sync token preserved
        renewed = await uow.subscriptions.upsert(
            "CALENDAR_WATCH", "primary", external_id="chan-2", resource_id="res-2",
            expires_at=clock.now() + timedelta(days=12))
        await uow.commit()
    assert renewed.id == sub.id
    assert renewed.last_message_number is None
    assert renewed.sync_token == "sync-1"
    async with uow_factory() as uow:
        assert await uow.subscriptions.get_by_external_id("chan-1") is None
        assert await uow.subscriptions.record_message_number("chan-2", 1) is True
        await uow.subscriptions.save_sync_token("CALENDAR_WATCH", "primary", None)
        await uow.commit()
        assert (await uow.subscriptions.get("CALENDAR_WATCH", "primary")).sync_token is None


async def test_meet_subscription_expiry_and_instance_link(uow_factory, clock: FrozenClock):
    inst, _ = await upsert(uow_factory, "recurring_1")
    async with uow_factory() as uow:
        await uow.subscriptions.upsert(
            "MEET_EVENTS", "//meet.googleapis.com/spaces/SYNTHOPS0001",
            external_id="subscriptions/synth-1", expires_at=clock.now() + timedelta(hours=2),
            meeting_instance_id=inst.id)
        await uow.subscriptions.upsert(
            "MEET_EVENTS", "//meet.googleapis.com/spaces/SYNTHSINGLE01",
            external_id="subscriptions/synth-2", expires_at=clock.now() + timedelta(days=3))
        # renewal without an instance keeps the existing link
        again = await uow.subscriptions.upsert(
            "MEET_EVENTS", "//meet.googleapis.com/spaces/SYNTHOPS0001",
            external_id="subscriptions/synth-1", expires_at=clock.now() + timedelta(hours=3))
        await uow.commit()
        expiring = await uow.subscriptions.list_expiring(clock.now() + timedelta(days=1))
        assert await uow.subscription_repo.deactivate(
            "MEET_EVENTS", "//meet.googleapis.com/spaces/SYNTHOPS0001")
        await uow.commit()
        assert await uow.subscriptions.list_expiring(clock.now() + timedelta(days=1)) == []
    assert again.meeting_instance_id == inst.id
    assert [s.external_id for s in expiring] == ["subscriptions/synth-1"]


async def test_invalid_subscription_kind(uow_factory):
    async with uow_factory() as uow:
        with pytest.raises(ValueError):
            await uow.subscriptions.upsert("NOPE", "x", external_id=None)
        with pytest.raises(ValueError):
            await uow.subscriptions.save_sync_token("NOPE", "x", "t")


async def test_audit_append_and_list(uow_factory, clock: FrozenClock):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        await uow.audit.append(AuditRecord(action=AuditAction.INVITATION_RECEIVED,
                                           actor="system", meeting_instance_id=inst.id,
                                           details={"sequence": 0}), request_id="req-1")
        await uow.audit.append(AuditRecord(action=AuditAction.INVITATION_ACCEPTED,
                                           actor="x" * 400, meeting_instance_id=inst.id,
                                           occurred_at=clock.now() + timedelta(seconds=1)))
        await uow.commit()
        rows = await uow.audit_repo.list_for_instance(inst.id)
    assert [r.action for r in rows] == [AuditAction.INVITATION_RECEIVED,
                                        AuditAction.INVITATION_ACCEPTED]
    assert rows[0].occurred_at == clock.now()
    assert rows[0].request_id == "req-1"
    assert rows[0].details == {"sequence": 0}
    assert len(rows[1].actor) == 320
