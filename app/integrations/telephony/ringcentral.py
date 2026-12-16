"""RingCentral phone dial-in: ``TelephonyClient`` backed by the ORCA phone agent.

RingCentral offers no REST API that can place a call, enter DTMF and capture its audio. The
**phone agent** (``phone-agent/``, Node + RingCentral Cloud Phone SDK) registers as a SIP
device on a dedicated RingEX extension and does the calling. This adapter only *publishes
dial orders* to a Pub/Sub topic. The agent pulls them over an exactly-once subscription, so
it needs no inbound network access.

Message (JSON, schema ``v`` = 1)::

    {"v": 1, "type": "dial", "call_id": "rc<32 hex>", "to": "+1...", "send_digits": "ww..#",
     "announcement": "...", "announce_delay_seconds": 8, "time_limit_seconds": 3600,
     "not_after": "2026-12-16T18:05:00Z"}
    {"v": 1, "type": "hangup", "call_id": "rc...", "not_after": "..."}

* ``call_id`` derives from ``call_key`` (the phone session), so a retried publish carries the
  same id and the agent ignores the duplicate.
* ``not_after`` makes stale orders (agent down, backlog) expire instead of dialing late.
* The number, PIN and DTMF live only in the message body. They are never in attributes or
  logs. The agent acks the message *before* dialing, then drops it.

The agent records the call itself and uploads the audio straight to the transcription bucket
(``gs://{bucket}/audio/rc/{call_id}/{recording_id}.wav``). It reports call events to
``POST /webhooks/ringcentral/events`` (Google OIDC, agent service account). RingCentral keeps
no recording, so ``download_recording``/``delete_recording`` have nothing to fetch or delete.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

from app.core.exceptions import PermanentExternalError
from app.domain.ports import Clock
from app.integrations.google_common.client import GoogleApiClient

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
PUBSUB_API = "https://pubsub.googleapis.com/v1"
CALL_ID_RE = re.compile(r"^rc[0-9a-f]{32}$")
RECORDING_ID_RE = re.compile(r"^rr[0-9a-f]{32}$")
_TOPIC_RE = re.compile(r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/topics/[A-Za-z][\w.~+%-]{2,254}$")
_CALL_KEY_NS = uuid.UUID("6f1c3a4e-2b7d-4c39-9a51-0e8b7d2f4c11")

Publisher = Callable[[dict[str, Any], Mapping[str, str]], Awaitable[str]]


def call_id_for(call_key: str | None) -> str:
    """Stable id per phone session; random when no key is given."""
    if call_key:
        return "rc" + uuid.uuid5(_CALL_KEY_NS, call_key).hex
    return "rc" + uuid.uuid4().hex


def recording_audio_uri(bucket: str, call_id: str, recording_id: str) -> str:
    """The only audio location the events webhook accepts for a call."""
    return f"gs://{bucket}/audio/rc/{call_id}/{recording_id}.wav"


class PubSubPublisher:
    """``topics.publish`` via REST with the runtime service account (ADC)."""

    def __init__(self, api: GoogleApiClient, topic: str) -> None:
        if not _TOPIC_RE.match(topic):
            raise ValueError("invalid Pub/Sub topic name")
        self._api = api
        self._topic = topic

    async def __call__(self, data: dict[str, Any], attributes: Mapping[str, str]) -> str:
        body = {"messages": [{
            "data": base64.b64encode(json.dumps(data, separators=(",", ":")).encode()).decode(),
            "attributes": dict(attributes),
        }]}
        resp = await self._api.post_json(f"{PUBSUB_API}/{self._topic}:publish", json=body)
        ids = resp.get("messageIds") or []
        return str(ids[0]) if ids else ""


class RingCentralTelephonyClient:
    """Implements ``app.domain.ports.TelephonyClient`` by publishing to the phone agent."""

    provider = "ringcentral"

    def __init__(self, *, publish: Publisher, clock: Clock, announcement: str,
                 announce_delay_seconds: int, command_ttl_seconds: int = 300) -> None:
        self._publish = publish
        self._clock = clock
        self._announcement = announcement
        self._announce_delay = max(0, announce_delay_seconds)
        self._ttl = timedelta(seconds=command_ttl_seconds)

    def _not_after(self) -> str:
        return (self._clock.now() + self._ttl).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def place_call(self, *, to: str, send_digits: str, twiml: str,
                         time_limit_seconds: int, status_callback: str,
                         recording_callback: str, call_key: str | None = None) -> str:
        # ``twiml`` and the callback URLs are Twilio concepts: the agent plays the announcement
        # itself and reports to its configured events URL.
        if not re.fullmatch(r"\+[1-9]\d{6,15}", to):
            raise PermanentExternalError("destination is not an E.164 number")
        call_id = call_id_for(call_key)
        message = {
            "v": SCHEMA_VERSION, "type": "dial", "call_id": call_id, "to": to,
            "send_digits": send_digits, "announcement": self._announcement,
            "announce_delay_seconds": self._announce_delay,
            "time_limit_seconds": int(time_limit_seconds), "not_after": self._not_after(),
        }
        await self._publish(message, {"type": "dial", "call_id": call_id})
        logger.info("ringcentral_dial_published", extra={"call_sid": call_id})
        return call_id

    async def hang_up(self, call_sid: str) -> None:
        if not CALL_ID_RE.match(call_sid):
            raise PermanentExternalError("invalid RingCentral call id")
        await self._publish({"v": SCHEMA_VERSION, "type": "hangup", "call_id": call_sid,
                             "not_after": self._not_after()},
                            {"type": "hangup", "call_id": call_sid})

    async def download_recording(self, recording_sid: str) -> tuple[bytes, str]:
        raise PermanentExternalError(
            "RingCentral recordings are uploaded to the transcription bucket by the agent")

    async def delete_recording(self, recording_sid: str) -> None:
        return None  # RingCentral stores nothing; the agent deletes its local file

    async def verify_signature(self, url: str, params: dict[str, str],
                               signature: str | None) -> bool:
        return False  # agent events are authenticated with Google OIDC, not signatures
