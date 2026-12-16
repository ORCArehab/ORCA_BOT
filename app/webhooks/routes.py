"""Inbound Google push endpoints (ARCHITECTURE §7).

* ``POST /webhooks/calendar`` — Calendar push channel notifications.
  Verification: ``X-Goog-Channel-Token`` (constant-time, A6) + channel id must be a known,
  active ``CALENDAR_WATCH`` row (+ resource id match) + monotonic ``X-Goog-Message-Number``
  replay guard. ``sync`` handshakes are acknowledged and ignored. Valid notifications enqueue
  ``CALENDAR_SYNC`` (idempotency key ``calendar-sync:push:{channel_id}:{message_number}``).

* ``POST /webhooks/workspace-events`` — Pub/Sub push of Workspace Events CloudEvents.
  Verification: Google-signed OIDC bearer from ``settings.pubsub_push_service_account``.
  CloudEvent attributes are read from the Pub/Sub message attributes ``ce-id``, ``ce-type``,
  ``ce-subject``, ``ce-time``, ``ce-source``; ``data`` is base64 JSON (resource name only).
  Valid events enqueue ``HANDLE_MEET_EVENT`` (key ``meet-event:{ce-id}``).

Replay window: ``ce-time`` and Pub/Sub ``publishTime`` must be within A6's
``check_event_freshness`` window (default 7 days old .. 5 min future); stale events are
audited and ACKed (204) without enqueueing. Duplicates inside the window are absorbed by the
job idempotency key.

Response policy: requests that are not a Pub/Sub envelope at all -> 400. A well-formed
envelope whose CloudEvent is unusable is audited and ACKed with 204 so Pub/Sub does not
redeliver it forever. Authentication failures -> 401 + ``WEBHOOK_REJECTED`` audit.
Handlers only enqueue + dispatch: all Google API work happens in the job runner.
Request bodies are never logged.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any, Protocol
from uuid import UUID

from fastapi import APIRouter, Request, Response

from app.core.config import Settings
from app.core.exceptions import AuthenticationError
from app.domain.enums import AuditAction, JobType
from app.domain.models import AuditRecord, WorkspaceEvent
from app.domain.ports import AuditLogger, Clock, RequestVerifier, TaskDispatcher, UnitOfWorkFactory
from app.integrations.google_common.timeutil import parse_rfc3339
from app.security.verification import check_event_freshness

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

CALENDAR_WATCH_KIND = "CALENDAR_WATCH"
MAX_BODY_BYTES = 256 * 1024
_IGNORED_STATES = frozenset({"sync"})


class WebhookContainer(Protocol):
    """The subset of ``app.container.Container`` (Agent 1) used by the webhooks."""

    settings: Settings
    clock: Clock
    uow_factory: UnitOfWorkFactory
    audit: AuditLogger
    dispatcher: TaskDispatcher
    request_verifier: RequestVerifier


def _container(request: Request) -> WebhookContainer:
    container: WebhookContainer = request.app.state.container
    return container


async def _audit_reject(c: WebhookContainer, target: str, reason: str,
                        **details: Any) -> None:
    logger.warning("webhook_rejected", extra={"target": target, "reason": reason})
    try:
        await c.audit.record(AuditRecord(
            action=AuditAction.WEBHOOK_REJECTED, actor="system", target=target,
            details={"reason": reason, **details}, occurred_at=c.clock.now()))
    except Exception:  # auditing must never turn a rejection into a 500
        logger.exception("webhook_reject_audit_failed")


async def _dispatch(c: WebhookContainer, job_id: UUID) -> None:
    try:
        await c.dispatcher.dispatch(job_id)
    except Exception:  # job row is the source of truth; reconcile re-dispatches
        logger.exception("webhook_dispatch_failed", extra={"job_id": str(job_id)})


# ============================================================================== Calendar
@router.post("/calendar", status_code=204)
async def calendar_push(request: Request) -> Response:
    c = _container(request)
    h = request.headers
    target = "/webhooks/calendar"
    try:
        await c.request_verifier.verify_calendar_channel_token(h.get("x-goog-channel-token"))
    except AuthenticationError:
        await _audit_reject(c, target, "invalid_channel_token",
                            channel_id=h.get("x-goog-channel-id"))
        return Response(status_code=401)

    channel_id = (h.get("x-goog-channel-id") or "").strip()
    resource_state = (h.get("x-goog-resource-state") or "").strip().lower()
    resource_id = (h.get("x-goog-resource-id") or "").strip()
    raw_number = (h.get("x-goog-message-number") or "").strip()
    if not channel_id or len(channel_id) > 512 or not raw_number.isdigit():
        await _audit_reject(c, target, "malformed_headers")
        return Response(status_code=400)
    message_number = int(raw_number)

    async with c.uow_factory() as uow:
        sub = await uow.subscriptions.get_by_external_id(channel_id)
        if sub is None or sub.kind != CALENDAR_WATCH_KIND or not sub.active:
            await uow.rollback()
            # 2xx: an unknown/stopped channel that still carries our token is stale; erroring
            # would only make Google retry. It expires on its own (and the renewal job stops
            # channels it replaces).
            await _audit_reject(c, target, "unknown_channel", channel_id=channel_id)
            return Response(status_code=204)
        if sub.resource_id and resource_id and sub.resource_id != resource_id:
            await uow.rollback()
            await _audit_reject(c, target, "resource_id_mismatch", channel_id=channel_id)
            return Response(status_code=204)
        fresh = await uow.subscriptions.record_message_number(channel_id, message_number)
        if not fresh:
            await uow.commit()
            logger.info("calendar_push_replay_ignored",
                        extra={"channel_id": channel_id, "message_number": message_number})
            return Response(status_code=204)
        if resource_state in _IGNORED_STATES:
            await uow.commit()
            logger.info("calendar_push_sync_handshake", extra={"channel_id": channel_id})
            return Response(status_code=204)
        job, created = await uow.jobs.enqueue(
            JobType.CALENDAR_SYNC,
            f"calendar-sync:push:{channel_id}:{message_number}",
            payload={"channel_id": channel_id, "resource_state": resource_state,
                     "message_number": message_number},
        )
        await uow.commit()
    if created:
        await _dispatch(c, job.id)
    logger.info("calendar_push_enqueued",
                extra={"channel_id": channel_id, "message_number": message_number,
                       "job_created": created})
    return Response(status_code=204)


# ============================================================================== Workspace Events
def parse_pubsub_envelope(body: dict[str, Any]) -> WorkspaceEvent:
    """Pub/Sub push envelope -> ``WorkspaceEvent``. Raises ``ValueError`` if unusable."""
    message = body.get("message")
    if not isinstance(message, dict):
        raise ValueError("missing message")
    attrs = message.get("attributes") or {}
    if not isinstance(attrs, dict):
        raise ValueError("attributes must be an object")
    ce_id = attrs.get("ce-id")
    ce_type = attrs.get("ce-type")
    if not isinstance(ce_id, str) or not ce_id or len(ce_id) > 400:
        raise ValueError("missing ce-id")
    if not isinstance(ce_type, str) or not ce_type or len(ce_type) > 200:
        raise ValueError("missing ce-type")
    payload: dict[str, Any] = {}
    data = message.get("data")
    if data:
        if not isinstance(data, str):
            raise ValueError("data must be base64 text")
        try:
            decoded = json.loads(base64.b64decode(data, validate=True))
        except (binascii.Error, ValueError) as exc:
            raise ValueError("data is not base64 JSON") from exc
        if not isinstance(decoded, dict):
            raise ValueError("data must be a JSON object")
        payload = decoded
    message_id = message.get("messageId") or message.get("message_id")
    return WorkspaceEvent(
        event_id=ce_id,
        event_type=ce_type,
        subject=attrs.get("ce-subject") or None,
        time=parse_rfc3339(attrs.get("ce-time")),
        source=attrs.get("ce-source") or None,
        payload=payload,
        pubsub_message_id=str(message_id) if message_id else None,
    )


@router.post("/workspace-events", status_code=204)
async def workspace_events_push(request: Request) -> Response:
    c = _container(request)
    target = "/webhooks/workspace-events"
    allowed = [a for a in [c.settings.pubsub_push_service_account] if a]
    try:
        await c.request_verifier.verify_google_oidc(
            request.headers.get("authorization"), allowed_service_accounts=allowed)
    except AuthenticationError:
        await _audit_reject(c, target, "invalid_oidc_token")
        return Response(status_code=401)

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        await _audit_reject(c, target, "body_too_large", size=len(raw))
        return Response(status_code=413)
    try:
        body = json.loads(raw)
    except ValueError:
        await _audit_reject(c, target, "invalid_json")
        return Response(status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("message"), dict):
        await _audit_reject(c, target, "not_a_pubsub_envelope")
        return Response(status_code=400)
    try:
        event = parse_pubsub_envelope(body)
    except ValueError as exc:
        # Authenticated Pub/Sub delivery with an unusable CloudEvent: ACK (204) so Pub/Sub
        # does not redeliver it forever; the audit trail keeps the evidence.
        msg_id = body["message"].get("messageId")
        await _audit_reject(c, target, "unparseable_cloudevent", error=str(exc),
                            pubsub_message_id=str(msg_id) if msg_id else None)
        return Response(status_code=204)

    publish_time = parse_rfc3339(body["message"].get("publishTime"))
    try:
        # Replay window (A6): bound ce-time and the Pub/Sub publishTime.
        check_event_freshness(event.time, c.clock.now())
        check_event_freshness(publish_time, c.clock.now())
    except AuthenticationError as exc:
        # Authenticated but stale/future-dated: audit and ACK (204) so Pub/Sub stops
        # redelivering; never enqueue.
        await _audit_reject(c, target, "stale_or_future_event", error=str(exc),
                            ce_id=event.event_id)
        return Response(status_code=204)

    async with c.uow_factory() as uow:
        job, created = await uow.jobs.enqueue(
            JobType.HANDLE_MEET_EVENT,
            f"meet-event:{event.event_id}",
            payload=event.model_dump(mode="json"),
        )
        await uow.commit()
    if created:
        await _dispatch(c, job.id)
    logger.info("workspace_event_enqueued",
                extra={"ce_type": event.event_type, "job_created": created})
    return Response(status_code=204)
