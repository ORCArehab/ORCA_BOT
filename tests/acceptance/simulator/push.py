"""Builders for inbound Google push deliveries (Calendar push + Pub/Sub push envelopes)."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime
from typing import Any

from .workspace import (
    MEET_STARTED,
    MEET_TRANSCRIPT_GENERATED,
    SimConference,
    SimTranscript,
    rfc3339,
)


def calendar_push_headers(channel: dict[str, Any], *, state: str, message_number: int,
                          token: str | None = None, omit_token: bool = False
                          ) -> dict[str, str]:
    """Headers Google Calendar sends with a push notification (body is empty).

    https://developers.google.com/workspace/calendar/api/guides/push#understanding-the-notification-message-format
    """
    exp_ms = int(channel["expiration"])
    from datetime import UTC
    from email.utils import format_datetime

    exp = format_datetime(datetime.fromtimestamp(exp_ms / 1000, UTC), usegmt=True)
    headers = {
        "X-Goog-Channel-ID": channel["id"],
        "X-Goog-Channel-Expiration": exp,
        "X-Goog-Resource-ID": channel["resourceId"],
        "X-Goog-Resource-URI": channel["resourceUri"],
        "X-Goog-Resource-State": state,
        "X-Goog-Message-Number": str(message_number),
        "Content-Length": "0",
    }
    tok = token if token is not None else channel.get("token")
    if tok is not None and not omit_token:
        headers["X-Goog-Channel-Token"] = tok
    return headers


def workspace_event_envelope(
    *,
    event_type: str,
    subject: str,
    data: dict[str, Any],
    subscription_name: str = "subscriptions/simsub-unknown",
    ce_id: str | None = None,
    ce_time: datetime | None = None,
    pubsub_subscription: str = "projects/orca-ai-test/subscriptions/orca-ai-workspace-events-push",
    message_id: str | None = None,
    publish_time: datetime | None = None,
) -> dict[str, Any]:
    """Pub/Sub push body carrying a Workspace Events CloudEvent.

    CloudEvent context attributes are Pub/Sub message attributes prefixed ``ce-``
    (binary content mode); the event payload is the base64 ``data``.
    """
    ce_id = ce_id or uuid.uuid4().hex
    attrs = {
        "ce-id": ce_id,
        "ce-source": f"//workspaceevents.googleapis.com/{subscription_name}",
        "ce-specversion": "1.0",
        "ce-type": event_type,
        "ce-subject": subject,
        "ce-time": rfc3339(ce_time) if ce_time else rfc3339(datetime.now().astimezone()),
        "ce-datacontenttype": "application/json; charset=utf-8",
    }
    msg_id = message_id or str(uuid.uuid4().int)[:16]
    return {
        "message": {
            "attributes": attrs,
            "data": base64.b64encode(json.dumps(data).encode()).decode(),
            "messageId": msg_id,
            "message_id": msg_id,
            "publishTime": rfc3339(publish_time or ce_time) if (publish_time or ce_time) else
            rfc3339(datetime.now().astimezone()),
        },
        "subscription": pubsub_subscription,
    }


def conference_started_envelope(conf: SimConference, *, subscription_name: str,
                                 ce_id: str | None = None, ce_time: datetime | None = None
                                 ) -> dict[str, Any]:
    return workspace_event_envelope(
        event_type=MEET_STARTED,
        subject=f"//meet.googleapis.com/{conf.space.name}",
        data={"conferenceRecord": {"name": conf.name}},
        subscription_name=subscription_name, ce_id=ce_id, ce_time=ce_time or conf.start,
    )


def transcript_generated_envelope(conf: SimConference, tr: SimTranscript, *,
                                  subscription_name: str, ce_id: str | None = None,
                                  ce_time: datetime | None = None) -> dict[str, Any]:
    return workspace_event_envelope(
        event_type=MEET_TRANSCRIPT_GENERATED,
        subject=f"//meet.googleapis.com/{conf.space.name}",
        data={"transcript": {"name": tr.name}},
        subscription_name=subscription_name, ce_id=ce_id, ce_time=ce_time,
    )
