"""Scenario 36 — phone dial-in transcription (Twilio + Google Cloud Speech-to-Text).

For Workspace editions without Meet transcripts the bot joins by phone: it dials the event's
Meet dial-in number + PIN at the scheduled start, announces the recording, stays silent, and
after the call the recording is transcribed (diarized "Speaker N") and analyzed like any
other transcript.

Acceptance criteria:
* exactly one call per meeting instance, placed at start + offset, to the event's dial-in
  number with the PIN as DTMF; the TwiML announces recording/transcription;
* Twilio callbacks are accepted only with a valid X-Twilio-Signature;
* the recording is moved to the transcription bucket, deleted at Twilio, the audio object is
  deleted after STT; the transcript ref is PHONE_STT (reference only, no content in the DB);
* the AI receives the diarized transcript; summary -> PENDING_REVIEW -> approval -> one email;
* the PIN never appears in logs or in the database;
* gates: disabled flag, READ_ONLY, HR sensitivity, non-allowlisted number prefix => no call;
  a rescheduled meeting is dialed once at the new time; a timed-out call request is never
  redialed; a cancelled meeting's recording is deleted, not transcribed.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import pytest
from app.core.exceptions import ExternalServiceError, TelephonyOutcomeUnknown
from app.integrations.telephony.mock import MockSpeech, MockTelephony
from app.integrations.telephony.twilio import compute_signature

from .support.flows import explain, invite
from .support.harness import BASE_URL
from .support.people import HR_ORGANIZER

PIN = "918273645"
NUMBER = "tel:+1-650-555-0199"
PHONE_SETTINGS: dict[str, Any] = {
    "phone_dialin_enabled": True,
    "phone_provider": "twilio",
    "twilio_account_sid": "AC" + "0" * 32,
    "twilio_from_number": "+15550100000",
    "twilio_auth_token_secret_name":
        "projects/orca-ai-test/secrets/orca-ai-twilio-auth-token/versions/latest",
    "transcription_bucket": "orca-ai-test-transcripts",
}


async def _harness(make_harness: Any, mode: str = "PILOT", **settings: Any) -> Any:
    tel, speech = MockTelephony(), MockSpeech()
    h = await make_harness(mode, container_overrides={"telephony": tel, "speech": speech},
                           **{**PHONE_SETTINGS, **settings})
    h.tel, h.speech = tel, speech
    return h


async def _invite_with_dialin(h: Any, *, number: str = NUMBER, region: str = "US",
                              **kw: Any) -> Any:
    ev = await invite(h, sync=False, **kw)
    ev.dial_in = (number, PIN, region)
    await h.sync_calendar()
    return ev


async def _twilio(h: Any, path: str, params: dict[str, str], *, token: str | None = None,
                  signature: str | None = None) -> Any:
    sig = signature if signature is not None else compute_signature(
        token or h.tel.auth_token, BASE_URL + path, params)
    r = await h.client.post(path, content=urlencode(params),
                            headers={"Content-Type": "application/x-www-form-urlencoded",
                                     "X-Twilio-Signature": sig})
    await h.drain()
    return r


async def _call_completes(h: Any, call_sid: str) -> str:
    r = await _twilio(h, "/webhooks/twilio/call-status",
                      {"CallSid": call_sid, "CallStatus": "in-progress", "AccountSid": "AC1"})
    assert r.status_code == 204
    r = await _twilio(h, "/webhooks/twilio/call-status",
                      {"CallSid": call_sid, "CallStatus": "completed", "CallDuration": "1800"})
    assert r.status_code == 204
    rec_sid = h.tel.add_recording()
    r = await _twilio(h, "/webhooks/twilio/recording",
                      {"CallSid": call_sid, "RecordingSid": rec_sid,
                       "RecordingStatus": "completed", "RecordingDuration": "1790"})
    assert r.status_code == 204
    return rec_sid


async def test_phone_dialin_end_to_end(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_with_dialin(h)
    assert h.state(ev) == "SCHEDULED", explain(h, ev)
    jobs = h.db.jobs("PHONE_DIAL_IN")
    assert len(jobs) == 1
    assert PIN not in str(h.db.jobs("PROCESS_INVITATION")), "PIN stored in a job payload"

    # nothing happens before the start
    await h.advance(minutes=30)
    assert h.tel.calls == []

    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    assert len(h.tel.calls) == 1, explain(h, ev)
    call = h.tel.calls[0]
    assert call.to == "+16505550199"
    assert call.send_digits.endswith(PIN + "#")
    assert "recorded and transcribed" in call.twiml
    expected_limit = (ev.end + timedelta(minutes=30) - h.clock.now()).total_seconds()
    assert abs(call.time_limit_seconds - expected_limit) <= 1
    assert call.status_callback == BASE_URL + "/webhooks/twilio/call-status"
    assert h.state(ev) == "IN_PROGRESS"

    # more reconciles never redial
    await h.advance(minutes=5)
    assert len(h.tel.calls) == 1

    h.clock.set(ev.end + timedelta(minutes=1))
    rec_sid = await _call_completes(h, call.call_sid)
    assert rec_sid in h.tel.deleted_recordings, "Twilio copy of the recording not deleted"
    session = h.db.one("select * from orca_ai.phone_sessions")
    assert session["status"] == "TRANSCRIBING" and session["recording_deleted"]

    await h.advance(minutes=2)
    row = h.inst(ev)
    assert row["state"] == "PENDING_REVIEW", explain(h, ev)
    refs = h.db.transcripts(row["id"])
    assert len(refs) == 1 and refs[0]["source"] == "PHONE_STT"
    assert refs[0]["content"] is None
    assert not any(u.startswith(f"gs://{h.speech.bucket}/audio/") for u in h.speech.objects), \
        "audio object not deleted after transcription"

    assert h.ai.call_count == 1
    user = h.ai.calls[0].user_content
    assert "Speaker 1" in user and "staff training" in user

    actions = {a["action"] for a in h.db.audit()}
    assert {"PHONE_CALL_PLACED", "PHONE_CALL_ENDED", "RECORDING_DELETED"} <= actions

    r = await h.approve(row["id"])
    assert r.status_code in (200, 202, 204), r.text
    await h.reconcile()
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert h.gmail_sends() == 1

    assert PIN not in h.logs.dump(), "dial-in PIN leaked into logs"
    assert PIN not in h.db.all_text(), "dial-in PIN stored in the database"


async def test_twilio_callback_requires_valid_signature(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_with_dialin(h)
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    call_sid = h.tel.calls[0].call_sid
    params = {"CallSid": call_sid, "CallStatus": "completed"}
    assert (await _twilio(h, "/webhooks/twilio/call-status", params,
                          token="wrong-token")).status_code == 403
    assert (await _twilio(h, "/webhooks/twilio/call-status", params,
                          signature="")).status_code == 403
    rec = h.tel.add_recording()
    forged = {"CallSid": call_sid, "RecordingSid": rec, "RecordingStatus": "completed"}
    assert (await _twilio(h, "/webhooks/twilio/recording", forged,
                          token="wrong-token")).status_code == 403
    assert h.db.jobs("TRANSCRIBE_RECORDING") == []
    assert h.db.audit("WEBHOOK_REJECTED")
    session = h.db.one("select status from orca_ai.phone_sessions")
    assert session["status"] == "DIALING"


@pytest.mark.parametrize("case", ["disabled", "read_only", "hr", "foreign_number",
                                  "no_dial_in"])
async def test_no_call_when_gated(make_harness, case):
    settings: dict[str, Any] = {}
    mode = "PILOT"
    if case == "disabled":
        settings["phone_dialin_enabled"] = False
    if case == "read_only":
        mode = "READ_ONLY"
    h = await _harness(make_harness, mode, **settings)
    kw: dict[str, Any] = {}
    if case == "hr":
        kw = {"organizer": HR_ORGANIZER, "summary": "HR disciplinary review (synthetic)"}
    if case == "no_dial_in":
        ev = await invite(h)
    else:
        ev = await _invite_with_dialin(
            h, number="tel:+44-20-7946-0000" if case == "foreign_number" else NUMBER,
            region="GB" if case == "foreign_number" else "US", **kw)
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    await h.advance(minutes=5)
    assert h.tel.calls == [], f"{case}: the bot must not dial"
    if case == "foreign_number":
        assert h.db.audit("CONFIG_VIOLATION")


async def test_rescheduled_meeting_dialed_once_at_new_time(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_with_dialin(h, start_in_minutes=60)
    old_start = ev.start
    h.sim.reschedule(ev, old_start + timedelta(hours=2))
    await h.sync_calendar()
    h.clock.set(old_start + timedelta(minutes=2))
    await h.reconcile()
    assert h.tel.calls == [], "dialed at the old time"
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    await h.advance(minutes=3)
    assert len(h.tel.calls) == 1


async def test_retryable_error_redials_but_timeout_never_does(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_with_dialin(h)
    h.tel.fail_next = ExternalServiceError("Twilio HTTP 503")
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    assert h.tel.calls == []
    await h.advance(minutes=5)
    assert len(h.tel.calls) == 1, "retryable failure should be retried once"

    h2_ev = await _invite_with_dialin(h, start_in_minutes=120)
    h.tel.fail_next = TelephonyOutcomeUnknown("timeout")
    h.clock.set(h2_ev.start + timedelta(minutes=2))
    await h.reconcile()
    await h.advance(minutes=10)
    assert len(h.tel.calls) == 1, "an unconfirmed call must never be redialed"
    statuses = sorted(r["status"] for r in h.db.q("select status from orca_ai.phone_sessions"))
    assert statuses == ["DIALING", "UNCONFIRMED"]


async def test_cancelled_meeting_recording_deleted_not_transcribed(make_harness):
    h = await _harness(make_harness)
    ev = await _invite_with_dialin(h)
    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    call_sid = h.tel.calls[0].call_sid
    h.sim.cancel(ev)
    await h.sync_calendar()
    assert h.state(ev) == "CANCELLED", explain(h, ev)
    rec_sid = await _call_completes(h, call_sid)
    assert rec_sid in h.tel.deleted_recordings
    assert h.speech.objects == {}, "cancelled meeting must not be transcribed"
    assert h.ai.call_count == 0
    session = h.db.one("select status, error_code from orca_ai.phone_sessions")
    assert session["error_code"] == "meeting_inactive"
