"""Scenario 37 — phone dial-in through RingCentral (phone agent + Pub/Sub dial orders).

Same meeting flow as scenario 36, with the RingCentral provider:
* the app publishes exactly one dial order per meeting instance; the PIN and number live only
  in the message body (never in attributes, logs or the database);
* a retried publish carries the same call id (the agent drops duplicates);
* agent events require a Google OIDC token from the agent service account;
* the agent's audio must sit at the call's own path in the transcription bucket; it is
  transcribed in place and deleted afterwards;
* a cancelled meeting's uploaded audio is deleted, not transcribed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

import pytest
from app.core.exceptions import ExternalServiceError
from app.integrations.telephony.mock import MockSpeech
from app.integrations.telephony.ringcentral import (
    RingCentralTelephonyClient,
    recording_audio_uri,
)

from .support.doubles import PermissiveVerifier
from .support.flows import explain, invite

PIN = "918273645"
NUMBER = "tel:+1-650-555-0199"
AGENT_SA = "orca-phone-agent@orca-ai-test.iam.gserviceaccount.com"
EVENTS = "/webhooks/ringcentral/events"
RC_SETTINGS: dict[str, Any] = {
    "phone_dialin_enabled": True,
    "phone_provider": "ringcentral",
    "ringcentral_command_topic": "projects/orca-ai-test/topics/orca-phone-commands",
    "ringcentral_agent_service_account": AGENT_SA,
    "transcription_bucket": "orca-ai-test-transcripts",
}


class _AgentVerifier(PermissiveVerifier):
    """For the agent allowlist, accepts ``Bearer sa:<email>`` only for an allowlisted email."""

    async def verify_google_oidc(self, authorization_header: str | None, *,
                                 allowed_service_accounts: Sequence[str]) -> str:
        from app.core.exceptions import WebhookVerificationError

        caller = await super().verify_google_oidc(
            authorization_header, allowed_service_accounts=allowed_service_accounts)
        if tuple(allowed_service_accounts) != (AGENT_SA,):
            return caller  # harness-internal calls (scheduler, tasks)
        email = (authorization_header or "").removeprefix("Bearer sa:")
        if email not in allowed_service_accounts:
            raise WebhookVerificationError("caller not allowlisted")
        return email


class _LateClock:
    target: Any = None

    def now(self) -> Any:
        return self.target.now()


class _Publisher:
    def __init__(self) -> None:
        self.messages: list[tuple[dict[str, Any], dict[str, str]]] = []
        self.fail_next: Exception | None = None

    async def __call__(self, data: dict[str, Any], attributes: Mapping[str, str]) -> str:
        self.messages.append((data, dict(attributes)))  # recorded even when "lost"
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        return str(len(self.messages))

    def dials(self) -> list[dict[str, Any]]:
        return [d for d, _ in self.messages if d["type"] == "dial"]


async def _harness(make_harness: Any, mode: str = "PILOT", **settings: Any) -> Any:
    clock, pub = _LateClock(), _Publisher()
    speech = MockSpeech(bucket=RC_SETTINGS["transcription_bucket"])
    tel = RingCentralTelephonyClient(publish=pub, clock=clock, announcement=(
        "This meeting is being recorded and transcribed."), announce_delay_seconds=8)
    h = await make_harness(mode, container_overrides={"telephony": tel, "speech": speech},
                           verifier=_AgentVerifier(), **{**RC_SETTINGS, **settings})
    clock.target = h.clock
    h.pub, h.speech = pub, speech
    return h


async def _invite_and_dial(h: Any) -> Any:
    ev = await invite(h, sync=False)
    ev.dial_in = (NUMBER, PIN, "US")
    await h.sync_calendar()
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    return ev


async def _event(h: Any, body: dict[str, Any], *, sa: str | None = AGENT_SA) -> Any:
    headers = {"Authorization": f"Bearer sa:{sa}"} if sa else {}
    r = await h.client.post(EVENTS, json=body, headers=headers)
    await h.drain()
    return r


async def _agent_finishes(h: Any, call_id: str) -> str:
    assert (await _event(h, {"call_id": call_id, "event": "answered"})).status_code == 204
    assert (await _event(h, {"call_id": call_id, "event": "completed",
                             "duration_seconds": 1790})).status_code == 204
    rec = "rr" + "ab" * 16
    uri = recording_audio_uri(h.settings.transcription_bucket, call_id, rec)
    h.speech.objects[uri] = b"RIFF-agent-upload"  # what the agent uploaded
    r = await _event(h, {"call_id": call_id, "event": "recording", "recording_id": rec,
                         "audio_uri": uri})
    assert r.status_code == 204
    return uri


async def test_ringcentral_dial_in_end_to_end(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_and_dial(h)
    dials = h.pub.dials()
    assert len(dials) == 1, explain(h, ev)
    msg, attrs = h.pub.messages[0]
    assert re.fullmatch(r"rc[0-9a-f]{32}", msg["call_id"])
    assert msg["to"] == "+16505550199"
    assert msg["send_digits"].endswith(PIN + "#")
    assert "recorded and transcribed" in msg["announcement"]
    assert msg["announce_delay_seconds"] == 8
    expected_limit = (ev.end + timedelta(minutes=30) - h.clock.now()).total_seconds()
    assert abs(msg["time_limit_seconds"] - expected_limit) <= 1
    assert msg["not_after"].endswith("Z")
    assert attrs == {"type": "dial", "call_id": msg["call_id"]}, "secrets in attributes"
    assert h.state(ev) == "IN_PROGRESS"

    await h.advance(minutes=5)
    assert len(h.pub.dials()) == 1, "redialed"

    h.clock.set(ev.end + timedelta(minutes=1))
    audio_uri = await _agent_finishes(h, msg["call_id"])
    assert h.verifier.oidc_calls[-1][1] == (AGENT_SA,)
    session = h.db.one("select * from orca_ai.phone_sessions")
    assert session["status"] == "TRANSCRIBING"
    assert session["call_sid"] == msg["call_id"]

    await h.advance(minutes=2)
    row = h.inst(ev)
    assert row["state"] == "PENDING_REVIEW", explain(h, ev)
    refs = h.db.transcripts(row["id"])
    assert len(refs) == 1
    assert refs[0]["source"] == "PHONE_STT"
    assert audio_uri not in h.speech.objects, "agent audio not deleted after transcription"
    assert "Speaker 1" in h.ai.calls[0].user_content
    actions = {a["action"] for a in h.db.audit()}
    assert {"PHONE_CALL_PLACED", "PHONE_CALL_ENDED", "RECORDING_DELETED"} <= actions

    r = await h.approve(row["id"])
    assert r.status_code in (200, 202, 204), r.text
    await h.reconcile()
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert PIN not in h.logs.dump(), "dial-in PIN leaked into logs"
    assert PIN not in h.db.all_text(), "dial-in PIN stored in the database"


async def test_retried_publish_reuses_call_id(make_harness):
    h = await _harness(make_harness)
    h.pub.fail_next = ExternalServiceError("pubsub 503")
    ev = await _invite_and_dial(h)
    await h.advance(minutes=3)
    ids = {d["call_id"] for d in h.pub.dials()}
    assert len(h.pub.dials()) == 2, explain(h, ev)
    assert len(ids) == 1, "a retried dial order must carry the same call id"


@pytest.mark.parametrize("sa", [None, "someone-else@orca-ai-test.iam.gserviceaccount.com"])
async def test_events_require_agent_identity(make_harness, sa):
    h = await _harness(make_harness)
    await _invite_and_dial(h)
    call_id = h.pub.dials()[0]["call_id"]
    r = await _event(h, {"call_id": call_id, "event": "completed"}, sa=sa)
    assert r.status_code == 401
    assert h.db.audit("WEBHOOK_REJECTED")
    assert h.db.one("select status from orca_ai.phone_sessions")["status"] == "DIALING"


@pytest.mark.parametrize("uri", [
    "gs://attacker-bucket/audio/rc/{call}/{rec}.wav",
    "gs://orca-ai-test-transcripts/stt/{call}/{rec}.wav",
    "gs://orca-ai-test-transcripts/audio/rc/rc{other}/{rec}.wav",
])
async def test_recording_outside_the_calls_own_path_is_rejected(make_harness, uri):
    h = await _harness(make_harness)
    await _invite_and_dial(h)
    call_id = h.pub.dials()[0]["call_id"]
    rec = "rr" + "cd" * 16
    r = await _event(h, {"call_id": call_id, "event": "recording", "recording_id": rec,
                         "audio_uri": uri.format(call=call_id, rec=rec, other="0" * 32)})
    assert r.status_code == 400
    assert h.db.jobs("TRANSCRIBE_RECORDING") == []


async def test_failed_call_is_recorded(make_harness):
    h = await _harness(make_harness)
    await _invite_and_dial(h)
    call_id = h.pub.dials()[0]["call_id"]
    r = await _event(h, {"call_id": call_id, "event": "failed", "reason": "sip_486 busy!"})
    assert r.status_code == 204
    session = h.db.one("select status, error_code from orca_ai.phone_sessions")
    assert session["status"] == "FAILED"
    assert session["error_code"] == "call_sip_486busy"
    assert h.db.audit("PHONE_CALL_FAILED")


async def test_cancelled_meeting_audio_deleted_not_transcribed(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_and_dial(h)
    call_id = h.pub.dials()[0]["call_id"]
    h.sim.cancel(ev)
    await h.sync_calendar()
    assert h.state(ev) == "CANCELLED", explain(h, ev)
    audio_uri = await _agent_finishes(h, call_id)
    assert audio_uri not in h.speech.objects, "uploaded audio not deleted"
    assert h.speech.operations == {}, "cancelled meeting must not be transcribed"
    assert h.ai.call_count == 0
