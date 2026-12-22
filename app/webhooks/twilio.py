"""Twilio voice callbacks for the phone dial-in transcriber.

* ``POST /webhooks/twilio/call-status`` — call answered / completed / failed.
* ``POST /webhooks/twilio/recording`` — recording completed (or absent) -> TRANSCRIBE_RECORDING.

Verification: ``X-Twilio-Signature`` (HMAC-SHA1 over the configured public URL + sorted form
parameters, constant-time compare). Unverified requests -> 403 + ``WEBHOOK_REJECTED`` audit.
Callbacks for unknown calls are acknowledged (204) and ignored. The form body is never logged
(it contains the dialed number); only SIDs and statuses are.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.core.config import Settings
from app.domain.enums import AuditAction, JobType, PhoneSessionStatus
from app.domain.models import AuditRecord
from app.domain.ports import AuditLogger, Clock, TaskDispatcher, TelephonyClient, UnitOfWorkFactory

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/twilio", tags=["webhooks"])

MAX_BODY_BYTES = 64 * 1024
P = PhoneSessionStatus
_CALL_SID_RE = re.compile(r"^CA[0-9a-f]{32}$")
_RECORDING_SID_RE = re.compile(r"^RE[0-9a-f]{32}$")
_ANSWERED = frozenset({"in-progress", "answered"})
_FAILED = frozenset({"busy", "failed", "no-answer", "canceled"})
_LIVE = frozenset({P.DIALING, P.IN_CALL, P.UNCONFIRMED})


class TwilioWebhookContainer(Protocol):
    settings: Settings
    clock: Clock
    uow_factory: UnitOfWorkFactory
    audit: AuditLogger
    dispatcher: TaskDispatcher
    telephony: TelephonyClient


def _container(request: Request) -> TwilioWebhookContainer:
    container: TwilioWebhookContainer = request.app.state.container
    return container


async def _reject(c: TwilioWebhookContainer, target: str, reason: str) -> Response:
    logger.warning("webhook_rejected", extra={"target": target, "reason": reason})
    try:
        await c.audit.record(AuditRecord(
            action=AuditAction.WEBHOOK_REJECTED, actor="system", target=target,
            details={"reason": reason}, occurred_at=c.clock.now()))
    except Exception:
        logger.exception("webhook_reject_audit_failed")
    return Response(status_code=403)


async def _verified_form(request: Request, c: TwilioWebhookContainer, path: str
                         ) -> dict[str, str] | None:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return None
    try:
        params = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    except UnicodeDecodeError:
        return None
    url = c.settings.public_base_url.rstrip("/") + path
    if request.url.query:
        url += "?" + request.url.query
    ok = await c.telephony.verify_signature(url, params,
                                            request.headers.get("x-twilio-signature"))
    return params if ok else None


async def _audit(uow: Any, c: TwilioWebhookContainer, action: AuditAction,
                 instance_id: UUID, target: str, details: dict[str, Any]) -> None:
    await uow.audit.append(AuditRecord(action=action, actor="system",
                                       meeting_instance_id=instance_id, target=target,
                                       details=details, occurred_at=c.clock.now()))


@router.post("/call-status", status_code=204)
async def twilio_call_status(request: Request) -> Response:
    c = _container(request)
    path = "/webhooks/twilio/call-status"
    params = await _verified_form(request, c, path)
    if params is None:
        return await _reject(c, path, "invalid_signature")
    call_sid = params.get("CallSid", "")
    status = params.get("CallStatus", "").lower()
    if not _CALL_SID_RE.match(call_sid):
        return Response(status_code=204)
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_by_call_sid(call_sid, for_update=True)
        if session is None:
            await uow.rollback()
            logger.info("twilio_status_unknown_call", extra={"call_sid": call_sid})
            return Response(status_code=204)
        now = c.clock.now()
        if status in _ANSWERED and session.status in (P.DIALING, P.UNCONFIRMED):
            session.status = P.IN_CALL
            session.call_started_at = session.call_started_at or now
        elif status == "completed" and session.status in _LIVE:
            session.status = P.ENDED
            session.call_ended_at = now
            session.call_started_at = session.call_started_at or now
            await _audit(uow, c, AuditAction.PHONE_CALL_ENDED, session.meeting_instance_id,
                         call_sid, {"duration_seconds": params.get("CallDuration")})
        elif status in _FAILED and session.status in _LIVE:
            session.status = P.FAILED
            session.error_code = f"call_{status}"[:64]
            await _audit(uow, c, AuditAction.PHONE_CALL_FAILED, session.meeting_instance_id,
                         call_sid, {"status": status})
        await uow.commit()
    logger.info("twilio_call_status", extra={"call_sid": call_sid, "call_status": status})
    return Response(status_code=204)


@router.post("/recording", status_code=204)
async def twilio_recording(request: Request) -> Response:
    c = _container(request)
    path = "/webhooks/twilio/recording"
    params = await _verified_form(request, c, path)
    if params is None:
        return await _reject(c, path, "invalid_signature")
    call_sid = params.get("CallSid", "")
    recording_sid = params.get("RecordingSid", "")
    rec_status = params.get("RecordingStatus", "").lower()
    if not _CALL_SID_RE.match(call_sid) or not _RECORDING_SID_RE.match(recording_sid):
        return Response(status_code=204)
    job_id: UUID | None = None
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_by_call_sid(call_sid, for_update=True)
        if session is None or session.recording_sid not in (None, recording_sid):
            await uow.rollback()
            logger.info("twilio_recording_ignored", extra={"call_sid": call_sid})
            return Response(status_code=204)
        if rec_status == "completed":
            session.recording_sid = recording_sid
            if session.status in _LIVE:
                session.status = P.ENDED
                session.call_ended_at = session.call_ended_at or c.clock.now()
            job, created = await uow.jobs.enqueue(
                JobType.TRANSCRIBE_RECORDING, f"transcribe:{recording_sid}",
                meeting_instance_id=session.meeting_instance_id,
                payload={"recording_sid": recording_sid})
            job_id = job.id if created else None
        elif rec_status in ("absent", "failed"):
            session.status = P.FAILED
            session.error_code = f"recording_{rec_status}"
            await _audit(uow, c, AuditAction.PHONE_CALL_FAILED, session.meeting_instance_id,
                         call_sid, {"recording_status": rec_status})
        await uow.commit()
    if job_id is not None:
        try:
            await c.dispatcher.dispatch(job_id)
        except Exception:  # the job row is the source of truth; reconcile re-dispatches
            logger.exception("webhook_dispatch_failed", extra={"job_id": str(job_id)})
    logger.info("twilio_recording_callback",
                extra={"call_sid": call_sid, "recording_sid": recording_sid,
                       "recording_status": rec_status})
    return Response(status_code=204)
