"""RingCentral phone-agent events for the phone dial-in transcriber.

``POST /webhooks/ringcentral/events`` with JSON::

    {"call_id": "rc<32 hex>", "event": "answered" | "completed" | "failed" | "recording",
     "reason": "...",                 # failed: e.g. "sip_486", "order_expired", "upload_failed"
     "duration_seconds": 1790,        # completed
     "recording_id": "rr<32 hex>",    # recording
     "audio_uri": "gs://<bucket>/audio/rc/<call_id>/<recording_id>.wav"}

Authentication: a Google-signed OIDC token (audience ``settings.push_auth_audience``) from
``settings.ringcentral_agent_service_account`` only. Anything else gets 401 and a
``WEBHOOK_REJECTED`` audit. The audio URI must be exactly the call's own location in the
transcription bucket. Events for unknown calls are acknowledged (204) and ignored. Bodies
are never logged.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol
from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.core.config import Settings
from app.core.exceptions import AuthenticationError
from app.domain.enums import AuditAction, JobType, PhoneSessionStatus
from app.domain.models import AuditRecord
from app.domain.ports import AuditLogger, Clock, RequestVerifier, TaskDispatcher, UnitOfWorkFactory
from app.integrations.telephony.ringcentral import (
    CALL_ID_RE,
    RECORDING_ID_RE,
    recording_audio_uri,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ringcentral", tags=["webhooks"])

PATH = "/webhooks/ringcentral/events"
MAX_BODY_BYTES = 16 * 1024
P = PhoneSessionStatus
_LIVE = frozenset({P.DIALING, P.IN_CALL, P.UNCONFIRMED})
_EVENTS = frozenset({"answered", "completed", "failed", "recording"})


class RingCentralWebhookContainer(Protocol):
    settings: Settings
    clock: Clock
    uow_factory: UnitOfWorkFactory
    audit: AuditLogger
    dispatcher: TaskDispatcher
    request_verifier: RequestVerifier


async def _reject(c: RingCentralWebhookContainer, reason: str, status: int) -> Response:
    logger.warning("webhook_rejected", extra={"target": PATH, "reason": reason})
    try:
        await c.audit.record(AuditRecord(
            action=AuditAction.WEBHOOK_REJECTED, actor="system", target=PATH,
            details={"reason": reason}, occurred_at=c.clock.now()))
    except Exception:
        logger.exception("webhook_reject_audit_failed")
    return Response(status_code=status)


async def _audit(uow: Any, c: RingCentralWebhookContainer, action: AuditAction,
                 instance_id: UUID, target: str, details: dict[str, Any]) -> None:
    await uow.audit.append(AuditRecord(action=action, actor="system",
                                       meeting_instance_id=instance_id, target=target,
                                       details=details, occurred_at=c.clock.now()))


def _reason(value: Any) -> str:
    text = "".join(ch for ch in str(value or "unknown") if ch.isalnum() or ch in "_-")
    return (text or "unknown")[:48]


@router.post("/events", status_code=204)
async def ringcentral_events(request: Request) -> Response:
    c: RingCentralWebhookContainer = request.app.state.container
    agent = c.settings.ringcentral_agent_service_account
    if not agent:
        return await _reject(c, "agent_not_configured", 401)
    try:
        await c.request_verifier.verify_google_oidc(
            request.headers.get("authorization"), allowed_service_accounts=[agent])
    except AuthenticationError:
        return await _reject(c, "invalid_oidc_token", 401)

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return await _reject(c, "body_too_large", 413)
    try:
        body = json.loads(raw)
    except ValueError:
        return await _reject(c, "invalid_json", 400)
    if not isinstance(body, dict):
        return await _reject(c, "invalid_json", 400)
    call_id = str(body.get("call_id") or "")
    event = str(body.get("event") or "")
    if not CALL_ID_RE.match(call_id) or event not in _EVENTS:
        return await _reject(c, "invalid_event", 400)

    recording_id = audio_uri = ""
    if event == "recording":
        recording_id = str(body.get("recording_id") or "")
        audio_uri = str(body.get("audio_uri") or "")
        bucket = c.settings.transcription_bucket
        if (not bucket or not RECORDING_ID_RE.match(recording_id)
                or audio_uri != recording_audio_uri(bucket, call_id, recording_id)):
            return await _reject(c, "invalid_audio_location", 400)

    job_id: UUID | None = None
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_by_call_sid(call_id, for_update=True)
        if session is None:
            await uow.rollback()
            logger.info("ringcentral_event_unknown_call", extra={"call_sid": call_id})
            return Response(status_code=204)
        iid = session.meeting_instance_id
        now = c.clock.now()
        if event == "answered" and session.status in (P.DIALING, P.UNCONFIRMED):
            session.status = P.IN_CALL
            session.call_started_at = session.call_started_at or now
        elif event == "completed" and session.status in _LIVE:
            session.status = P.ENDED
            session.call_ended_at = now
            session.call_started_at = session.call_started_at or now
            duration = body.get("duration_seconds")
            await _audit(uow, c, AuditAction.PHONE_CALL_ENDED, iid, call_id,
                         {"duration_seconds": duration if isinstance(duration, int) else None})
        elif event == "failed" and (session.status in _LIVE or (
                session.status == P.ENDED and session.recording_sid is None)):
            # ENDED without a recording: the agent could not upload the audio.
            reason = _reason(body.get("reason"))
            session.status = P.FAILED
            session.error_code = f"call_{reason}"[:64]
            await _audit(uow, c, AuditAction.PHONE_CALL_FAILED, iid, call_id,
                         {"reason": reason})
        elif event == "recording" and session.recording_sid in (None, recording_id):
            session.recording_sid = recording_id
            session.audio_uri = audio_uri
            if session.status in _LIVE:
                session.status = P.ENDED
                session.call_ended_at = session.call_ended_at or now
            job, created = await uow.jobs.enqueue(
                JobType.TRANSCRIBE_RECORDING, f"transcribe:{recording_id}",
                meeting_instance_id=iid, payload={"recording_sid": recording_id})
            job_id = job.id if created else None
        await uow.commit()
    if job_id is not None:
        try:
            await c.dispatcher.dispatch(job_id)
        except Exception:  # the job row is the source of truth; reconcile re-dispatches
            logger.exception("webhook_dispatch_failed", extra={"job_id": str(job_id)})
    logger.info("ringcentral_event", extra={"call_sid": call_id, "call_event": event})
    return Response(status_code=204)
