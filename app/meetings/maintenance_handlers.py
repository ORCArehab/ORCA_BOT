"""DISTRIBUTE_SUMMARY, RENEW_SUBSCRIPTIONS and RETENTION_SWEEP handlers."""

from __future__ import annotations

import dataclasses
import logging
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from app.core.exceptions import DeliveryError, ExternalServiceError, OrcaError
from app.domain.enums import AuditAction, DeliveryStatus, MeetingState, SummaryStatus
from app.meetings.common import fail_instance, payload_uuid, require_instance_id
from app.meetings.constants import (
    CALENDAR_WATCH_KIND,
    MEET_EVENTS_KIND,
    NOTICE_PROCESSING_FAILED,
    RENEW_HORIZON_HOURS,
    calendar_watch_target,
    space_from_target,
)
from app.meetings.lifecycle_service import MeetingLifecycle, append_audit, commit, state_of
from app.meetings.meet_handlers import ensure_meet_subscription
from app.workers.jobs import JobContext

if TYPE_CHECKING:
    from app.container import Container

logger = logging.getLogger(__name__)

S = MeetingState
# Instances that still need Meet events for their space.
NEEDS_MEET_EVENTS = frozenset({S.INVITED, S.ACCEPTED, S.SCHEDULED, S.IN_PROGRESS,
                               S.AWAITING_TRANSCRIPT})
CALENDAR_WEBHOOK_PATH = "/webhooks/calendar"


# ---------------------------------------------------------------------------------------------
# DISTRIBUTE_SUMMARY
# ---------------------------------------------------------------------------------------------


async def handle_distribute_summary(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    summary_id = payload_uuid(ctx.job.payload, "summary_id")
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid)
        summary = await uow.summaries.get(summary_id)
        if inst is None or summary is None or summary.meeting_instance_id != iid:
            logger.warning("distribute: instance/summary mismatch or missing")
            return
        if state_of(inst) != S.DISTRIBUTING or summary.status != SummaryStatus.APPROVED:
            logger.info("distribute: nothing to do", extra={"state": str(state_of(inst))})
            return

    done = await c.distributor.distribute(summary_id)
    if not done:
        if await _only_unconfirmed_sends_left(ctx, iid, summary_id):
            return  # job completes; meeting stays DISTRIBUTING for operator review
        raise DeliveryError("some deliveries are not final yet; will retry")

    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is not None and state_of(inst) == S.DISTRIBUTING:
            await MeetingLifecycle(c.clock).transition(uow, inst, S.COMPLETED,
                                                       reason="distributed")
            await commit(uow)


FINAL_DELIVERY_STATES = frozenset({DeliveryStatus.SENT, DeliveryStatus.SUPPRESSED,
                                   DeliveryStatus.ABANDONED})
DELIVERY_UNCONFIRMED = "DELIVERY_UNCONFIRMED"


async def _only_unconfirmed_sends_left(ctx: JobContext, iid: UUID, summary_id: UUID) -> bool:
    """True when every non-final delivery is a stale SENDING row (provider may have accepted
    the message before a crash; outcome unknown). Retrying cannot help and must not resend
    (ARCHITECTURE §6): mark the meeting DELIVERY_UNCONFIRMED for operator review instead of
    failing it (no PROCESSING_FAILED notice — the recap may well have been delivered)."""
    c = ctx.container
    cutoff = c.clock.now() - timedelta(seconds=c.settings.job_lease_seconds)
    async with c.uow_factory() as uow:
        pending = [d for d in await uow.deliveries.list_for_summary(summary_id)
                   if d.status not in FINAL_DELIVERY_STATES]
        if not pending or not all(
                d.status == DeliveryStatus.SENDING and d.updated_at is not None
                and d.updated_at < cutoff for d in pending):
            return False
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is None or state_of(inst) != S.DISTRIBUTING:
            return True
        for d in pending:
            logger.warning("stale SENDING delivery requires operator review", extra={
                "event": "stale_sending_delivery", "delivery_id": str(d.id),
                "channel": str(d.channel), "meeting_instance_id": str(iid)})
        if inst.state_reason != DELIVERY_UNCONFIRMED:
            inst.state_reason = DELIVERY_UNCONFIRMED
            await append_audit(uow, c.clock, AuditAction.DELIVERY_FAILED, instance_id=iid,
                               target=str(summary_id), details={
                                   "reason": DELIVERY_UNCONFIRMED,
                                   "delivery_ids": [str(d.id) for d in pending],
                                   "channels": sorted({str(d.channel) for d in pending})})
            await commit(uow)
    return True


async def distribute_failed(ctx: JobContext, error: OrcaError) -> None:
    iid = ctx.job.meeting_instance_id
    if iid is not None:
        await fail_instance(ctx.container, iid, allowed_from={S.DISTRIBUTING},
                            error_code=error.code, job_type=str(ctx.job.job_type),
                            notice=NOTICE_PROCESSING_FAILED)


# ---------------------------------------------------------------------------------------------
# RENEW_SUBSCRIPTIONS
# ---------------------------------------------------------------------------------------------


async def ensure_calendar_watch(c: Container) -> str:
    """Create the bot-calendar push channel if absent, or replace it when expiring
    (new channel id first, then stop the old one: no notification gap)."""
    if not c.capabilities.modify_calendar:
        return "disabled"
    target = calendar_watch_target(c.settings.calendar_id)
    horizon = c.clock.now() + timedelta(hours=RENEW_HORIZON_HOURS)
    async with c.uow_factory() as uow:
        sub = await uow.subscriptions.get(CALENDAR_WATCH_KIND, target)
        old_channel = sub.external_id if sub is not None else None
        old_resource = sub.resource_id if sub is not None else None
        healthy = (sub is not None and sub.active and sub.external_id is not None
                   and sub.expires_at is not None and sub.expires_at > horizon)
    if healthy:
        return "ok"
    token = await c.secrets.get_secret(c.settings.calendar_channel_token_secret_name)
    channel = await c.calendar.watch(
        f"orca-{uuid.uuid4()}", token,
        c.settings.public_base_url.rstrip("/") + CALENDAR_WEBHOOK_PATH,
        c.settings.calendar_watch_ttl_seconds,
    )
    del token
    async with c.uow_factory() as uow:
        await uow.subscriptions.upsert(CALENDAR_WATCH_KIND, target,
                                       external_id=channel.channel_id,
                                       resource_id=channel.resource_id,
                                       expires_at=channel.expiration)
        await commit(uow)
    if old_channel and old_resource:
        try:
            await c.calendar.stop_channel(old_channel, old_resource)
        except OrcaError as exc:
            logger.warning("stopping old calendar channel failed (it will expire)",
                           extra={"error_code": exc.code})
    return "renewed" if old_channel else "created"


async def _space_still_needed(c: Container, space: str) -> bool:
    now = c.clock.now()
    async with c.uow_factory() as uow:
        instances = await uow.meetings.find_instances_for_space(
            space, around=now, tolerance_minutes=14 * 24 * 60)
    return any(state_of(i) in NEEDS_MEET_EVENTS for i in instances)


async def handle_renew_subscriptions(ctx: JobContext) -> None:
    c = ctx.container
    failures = 0
    stats: dict[str, int] = {}

    def bump(key: str) -> None:
        stats[key] = stats.get(key, 0) + 1

    try:
        bump(f"calendar_{await ensure_calendar_watch(c)}")
    except ExternalServiceError as exc:
        failures += 1
        logger.warning("calendar watch renewal failed", extra={"error_code": exc.code})

    horizon = c.clock.now() + timedelta(hours=RENEW_HORIZON_HOURS)
    async with c.uow_factory() as uow:
        expiring = [(s.target_resource, s.meeting_instance_id)
                    for s in await uow.subscriptions.list_expiring(horizon)
                    if s.kind == MEET_EVENTS_KIND and s.active]
        active_instances = await uow.meetings.list_in_states(
            [S.SCHEDULED, S.IN_PROGRESS], limit=500)
        upcoming_spaces = {(i.meet_space_name, i.id) for i in active_instances
                           if i.meet_space_name}

    spaces: dict[str, Any] = {}
    for target, iid in expiring:
        space = space_from_target(target)
        if space and await _space_still_needed(c, space):
            spaces[space] = iid
        else:
            bump("meet_left_to_expire")
    for space, iid in upcoming_spaces:
        spaces.setdefault(space, iid)

    for space, iid in spaces.items():
        try:
            outcome = await ensure_meet_subscription(
                c, space, instance_id=iid, min_remaining=timedelta(hours=RENEW_HORIZON_HOURS))
            bump(f"meet_{outcome}")
        except ExternalServiceError as exc:
            failures += 1
            logger.warning("meet subscription renewal failed", extra={"error_code": exc.code})
    logger.info("subscriptions renewed", extra={"stats": stats, "failures": failures})
    if failures:
        raise ExternalServiceError(f"{failures} subscription renewals failed; will retry")


# ---------------------------------------------------------------------------------------------
# RETENTION_SWEEP
# ---------------------------------------------------------------------------------------------


def _report_dict(report: object) -> dict[str, Any]:
    if isinstance(report, BaseModel):
        return report.model_dump(mode="json")
    if dataclasses.is_dataclass(report) and not isinstance(report, type):
        return dataclasses.asdict(report)
    return {"report": str(report)}


async def handle_retention_sweep(ctx: JobContext) -> None:
    from app.database.retention import run_retention

    c = ctx.container
    async with c.uow_factory() as uow:
        report = await run_retention(uow, c.clock.now(), c.settings)
        await commit(uow)
    logger.info("retention sweep completed", extra={"retention": _report_dict(report)})
