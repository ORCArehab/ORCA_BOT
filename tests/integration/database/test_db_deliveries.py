"""DeliveryRepository integration tests: dedupe, CAS claim, retry tracking."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from a3_db_helpers import analysis_result, upsert

from app.core.clock import FrozenClock
from app.core.exceptions import NotFoundError
from app.database.repositories import delivery_idempotency_key
from app.domain.enums import DeliveryChannel, DeliveryStatus

pytestmark = pytest.mark.integration


async def _summary(uow_factory):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        s = await uow.summaries.create(inst.id, analysis_result(), transcript_sha256=None,
                                       expires_at=None, status="APPROVED")
        await uow.commit()
    return inst, s


async def test_get_or_create_dedupes(uow_factory):
    inst, s = await _summary(uow_factory)
    async with uow_factory() as uow:
        d1 = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                                "Alex.Rivera@orcarehab.com")
        d2 = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                                " alex.rivera@orcarehab.com ")
        chat = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.CHAT,
                                                  "spaces/AAAASynth")
        notice = await uow.deliveries.get_or_create(None, inst.id, DeliveryChannel.EMAIL,
                                                    "alex.rivera@orcarehab.com",
                                                    kind="NO_TRANSCRIPT")
        notice2 = await uow.deliveries.get_or_create(None, inst.id, DeliveryChannel.EMAIL,
                                                     "alex.rivera@orcarehab.com",
                                                     kind="NO_TRANSCRIPT")
        await uow.commit()
        listed = await uow.deliveries.list_for_summary(s.id)
    assert d1.id == d2.id
    assert notice.id == notice2.id
    assert len({d1.id, chat.id, notice.id}) == 3
    assert d1.recipient == "alex.rivera@orcarehab.com"
    assert chat.recipient == "spaces/AAAASynth"
    assert d1.idempotency_key == delivery_idempotency_key(
        inst.id, "SUMMARY", s.id, DeliveryChannel.EMAIL, "alex.rivera@orcarehab.com")
    assert len(d1.idempotency_key) == 64
    assert notice.kind == "NO_TRANSCRIPT"
    assert notice.summary_id is None
    assert {d.id for d in listed} == {d1.id, chat.id}


async def test_get_or_create_validation(uow_factory):
    inst, _ = await upsert(uow_factory)
    async with uow_factory() as uow:
        with pytest.raises(ValueError):
            await uow.deliveries.get_or_create(None, inst.id, DeliveryChannel.EMAIL, "a@b.c")
        with pytest.raises(ValueError):
            await uow.deliveries.get_or_create(None, inst.id, DeliveryChannel.EMAIL, "a@b.c",
                                               kind="SOMETHING")


async def test_claim_retry_and_final_states(uow_factory, clock: FrozenClock):
    inst, s = await _summary(uow_factory)
    async with uow_factory() as uow:
        d = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                               "alex.rivera@orcarehab.com")
        c1 = await uow.deliveries.claim_for_send(d.id)
        assert c1.status == DeliveryStatus.SENDING
        assert c1.attempts == 1
        assert await uow.deliveries.claim_for_send(d.id) is None  # already SENDING
        await uow.deliveries.mark_failed(d.id, "DeliveryError: 503",
                                         next_attempt_at=clock.now() + timedelta(minutes=5))
        await uow.commit()
        assert await uow.deliveries.claim_for_send(d.id) is None  # not yet due
        assert await uow.delivery_repo.list_retry_due() == []
    clock.advance(minutes=5)
    async with uow_factory() as uow:
        assert [x.id for x in await uow.delivery_repo.list_retry_due()] == [d.id]
        c2 = await uow.deliveries.claim_for_send(d.id)
        assert c2.attempts == 2
        await uow.deliveries.mark_sent(d.id, "gmail-msg-synthetic-1")
        await uow.deliveries.mark_failed(d.id, "late error", next_attempt_at=None)  # no-op
        await uow.commit()
        assert await uow.deliveries.claim_for_send(d.id) is None
        final = await uow.delivery_repo.get(d.id)
    assert final.status == DeliveryStatus.SENT
    assert final.provider_message_id == "gmail-msg-synthetic-1"
    assert final.sent_at == clock.now()
    assert final.last_error is None


async def test_abandon_and_suppress(uow_factory, clock: FrozenClock):
    inst, s = await _summary(uow_factory)
    async with uow_factory() as uow:
        a = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                               "x@orcarehab.com")
        b = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.CHAT, "spaces/S1")
        await uow.deliveries.claim_for_send(a.id)
        await uow.deliveries.mark_failed(a.id, "PermanentDeliveryError", next_attempt_at=None)
        await uow.deliveries.mark_suppressed(b.id, "delivery disabled (MOCK mode)")
        await uow.commit()
        rows = {r.id: r for r in await uow.deliveries.list_for_summary(s.id)}
        assert await uow.deliveries.claim_for_send(a.id) is None
        assert await uow.deliveries.claim_for_send(b.id) is None
        with pytest.raises(NotFoundError):
            await uow.deliveries.mark_sent(uuid.uuid4(), None)
    assert rows[a.id].status == DeliveryStatus.ABANDONED
    assert rows[b.id].status == DeliveryStatus.SUPPRESSED
    assert rows[b.id].status_reason == "delivery disabled (MOCK mode)"


async def test_stuck_sending_listed(uow_factory, clock: FrozenClock):
    inst, s = await _summary(uow_factory)
    async with uow_factory() as uow:
        d = await uow.deliveries.get_or_create(s.id, inst.id, DeliveryChannel.EMAIL,
                                               "y@orcarehab.com")
        await uow.deliveries.claim_for_send(d.id)
        await uow.commit()
    clock.advance(minutes=30)
    async with uow_factory() as uow:
        stuck = await uow.delivery_repo.list_stuck_sending(
            older_than=clock.now() - timedelta(minutes=10))
        by_instance = await uow.delivery_repo.list_for_instance(inst.id, kind="SUMMARY")
    assert [x.id for x in stuck] == [d.id]
    assert [x.id for x in by_instance] == [d.id]
