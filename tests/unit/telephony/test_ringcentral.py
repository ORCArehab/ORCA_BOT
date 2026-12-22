"""RingCentral adapter: dial-order format, deterministic call ids, Pub/Sub publishing."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from app.core.exceptions import PermanentExternalError
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.telephony.ringcentral import (
    CALL_ID_RE,
    PubSubPublisher,
    RingCentralTelephonyClient,
    call_id_for,
    recording_audio_uri,
)

TOPIC = "projects/orca-ai-test/topics/orca-phone-commands"
NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)


class _Clock:
    def now(self) -> datetime:
        return NOW


class _Token:
    async def get_access_token(self) -> str:
        return "synthetic-access-token"


def _client(sink: list[tuple[dict[str, Any], dict[str, str]]]) -> RingCentralTelephonyClient:
    async def publish(data: dict[str, Any], attrs: Mapping[str, str]) -> str:
        sink.append((data, dict(attrs)))
        return "1"

    return RingCentralTelephonyClient(publish=publish, clock=_Clock(), announcement="Hello.",
                                      announce_delay_seconds=8, command_ttl_seconds=300)


async def test_dial_order_contents_and_secret_free_attributes():
    sink: list[tuple[dict[str, Any], dict[str, str]]] = []
    call_id = await _client(sink).place_call(
        to="+16505550199", send_digits="ww123#", twiml="<Response/>", time_limit_seconds=600,
        status_callback="https://x/a", recording_callback="https://x/b", call_key="session-1")
    data, attrs = sink[0]
    assert call_id == data["call_id"] == call_id_for("session-1")
    assert CALL_ID_RE.match(call_id)
    assert data == {"v": 1, "type": "dial", "call_id": call_id, "to": "+16505550199",
                    "send_digits": "ww123#", "announcement": "Hello.",
                    "announce_delay_seconds": 8, "time_limit_seconds": 600,
                    "not_after": "2026-12-16T18:05:00Z"}
    assert attrs == {"type": "dial", "call_id": call_id}


async def test_call_ids_are_stable_per_key_and_random_without():
    assert call_id_for("k") == call_id_for("k")
    assert call_id_for("k") != call_id_for("k2")
    assert call_id_for(None) != call_id_for(None)


async def test_rejects_non_e164_and_bad_hangup_ids():
    client = _client([])
    with pytest.raises(PermanentExternalError):
        await client.place_call(to="6505550199", send_digits="1#", twiml="",
                                time_limit_seconds=60, status_callback="",
                                recording_callback="")
    with pytest.raises(PermanentExternalError):
        await client.hang_up("CA" + "0" * 32)


async def test_hangup_and_recording_semantics():
    sink: list[tuple[dict[str, Any], dict[str, str]]] = []
    client = _client(sink)
    cid = call_id_for("x")
    await client.hang_up(cid)
    assert sink[0][0] == {"v": 1, "type": "hangup", "call_id": cid,
                          "not_after": "2026-12-16T18:05:00Z"}
    await client.delete_recording("rr" + "0" * 32)  # nothing stored at RingCentral
    with pytest.raises(PermanentExternalError):
        await client.download_recording("rr" + "0" * 32)
    assert await client.verify_signature("u", {}, "sig") is False
    assert recording_audio_uri("b", cid, "rr1") == f"gs://b/audio/rc/{cid}/rr1.wav"


@respx.mock
async def test_pubsub_publisher_posts_base64_json():
    route = respx.post(f"https://pubsub.googleapis.com/v1/{TOPIC}:publish").mock(
        return_value=httpx.Response(200, json={"messageIds": ["42"]}))
    async with httpx.AsyncClient() as http:
        pub = PubSubPublisher(GoogleApiClient(http, _Token(), max_retries=0), TOPIC)
        assert await pub({"type": "dial", "to": "+1"}, {"type": "dial"}) == "42"
    body = json.loads(route.calls.last.request.content)
    msg = body["messages"][0]
    assert json.loads(base64.b64decode(msg["data"])) == {"type": "dial", "to": "+1"}
    assert msg["attributes"] == {"type": "dial"}
    with pytest.raises(ValueError):
        PubSubPublisher(GoogleApiClient(httpx.AsyncClient(), _Token()), "not-a-topic")
