"""Twilio adapter: request shape, error mapping, recording handling, signature checks."""

from __future__ import annotations

import base64
import hashlib
import hmac
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.core.exceptions import (
    ExternalServiceError,
    PermanentExternalError,
    RateLimited,
    TelephonyOutcomeUnknown,
)
from app.integrations.telephony.twilio import (
    TwilioTelephonyClient,
    check_sid,
    compute_signature,
    signature_valid,
)

ACCOUNT = "AC" + "a" * 32
CALL = "CA" + "b" * 32
REC = "RE" + "c" * 32
BASE = f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT}"
TOKEN = "synthetic-twilio-token"


class _Secrets:
    def __init__(self) -> None:
        self.reads = 0

    async def get_secret(self, name: str) -> str:
        self.reads += 1
        return TOKEN + "\n"

    async def set_secret(self, name: str, value: str) -> None:  # pragma: no cover
        raise AssertionError


def _client(http: httpx.AsyncClient) -> TwilioTelephonyClient:
    return TwilioTelephonyClient(http=http, secrets=_Secrets(), account_sid=ACCOUNT,
                                 auth_token_secret_name="projects/p/secrets/t/versions/1",
                                 from_number="+15550100000")


async def _place(client: TwilioTelephonyClient) -> str:
    return await client.place_call(
        to="+16505550199", send_digits="ww123#", twiml="<Response/>", time_limit_seconds=600,
        status_callback="https://orca.example/webhooks/twilio/call-status",
        recording_callback="https://orca.example/webhooks/twilio/recording")


@respx.mock
async def test_place_call_sends_recorded_call_with_callbacks():
    route = respx.post(f"{BASE}/Calls.json").mock(
        return_value=httpx.Response(201, json={"sid": CALL}))
    async with httpx.AsyncClient() as http:
        assert await _place(_client(http)) == CALL
    req = route.calls.last.request
    form = parse_qs(req.content.decode())
    assert form["To"] == ["+16505550199"]
    assert form["From"] == ["+15550100000"]
    assert form["SendDigits"] == ["ww123#"]
    assert form["Record"] == ["true"]
    assert form["TimeLimit"] == ["600"]
    assert form["RecordingChannels"] == ["mono"]
    assert form["StatusCallbackEvent"] == ["answered", "completed"]
    assert form["RecordingStatusCallbackEvent"] == ["completed", "absent"]
    expected = base64.b64encode(f"{ACCOUNT}:{TOKEN}".encode()).decode()
    assert req.headers["Authorization"] == f"Basic {expected}"


@respx.mock
@pytest.mark.parametrize(("status", "exc", "retryable"), [
    (503, ExternalServiceError, True), (429, RateLimited, True),
    (400, PermanentExternalError, False), (401, PermanentExternalError, False)])
async def test_place_call_error_mapping(status, exc, retryable):
    respx.post(f"{BASE}/Calls.json").mock(return_value=httpx.Response(status, json={}))
    async with httpx.AsyncClient() as http:
        with pytest.raises(exc) as info:
            await _place(_client(http))
    assert info.value.retryable is retryable


@respx.mock
async def test_place_call_timeout_is_unknown_outcome_and_not_retryable():
    respx.post(f"{BASE}/Calls.json").mock(side_effect=httpx.ReadTimeout("slow"))
    async with httpx.AsyncClient() as http:
        with pytest.raises(TelephonyOutcomeUnknown) as info:
            await _place(_client(http))
    assert info.value.retryable is False


@respx.mock
async def test_place_call_rejects_malformed_sid():
    respx.post(f"{BASE}/Calls.json").mock(return_value=httpx.Response(201, json={"sid": "x"}))
    async with httpx.AsyncClient() as http:
        with pytest.raises(PermanentExternalError):
            await _place(_client(http))


@respx.mock
async def test_recording_download_hang_up_and_idempotent_delete():
    respx.get(f"{BASE}/Recordings/{REC}.mp3").mock(
        return_value=httpx.Response(200, content=b"ID3data"))
    hang = respx.post(f"{BASE}/Calls/{CALL}.json").mock(return_value=httpx.Response(200))
    respx.delete(f"{BASE}/Recordings/{REC}.json").mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as http:
        c = _client(http)
        assert await c.download_recording(REC) == (b"ID3data", "audio/mpeg")
        await c.hang_up(CALL)
        await c.delete_recording(REC)  # already gone: not an error
    assert parse_qs(hang.calls.last.request.content.decode()) == {"Status": ["completed"]}


async def test_sids_are_validated_before_use_in_urls():
    async with httpx.AsyncClient() as http:
        c = _client(http)
        for bad in ("RE../../Calls", "re" + "c" * 32, CALL):
            with pytest.raises(PermanentExternalError):
                await c.delete_recording(bad)
    assert check_sid(REC, "RE") == REC


def test_signature_matches_reference_algorithm_and_rejects_tampering():
    url = "https://orca.example/webhooks/twilio/recording"
    params = {"CallSid": CALL, "RecordingSid": REC, "RecordingStatus": "completed"}
    data = url + "".join(k + params[k] for k in sorted(params))
    ref = base64.b64encode(hmac.new(TOKEN.encode(), data.encode(), hashlib.sha1).digest())
    sig = compute_signature(TOKEN, url, params)
    assert sig == ref.decode()
    assert signature_valid(TOKEN, url, params, sig)
    assert not signature_valid(TOKEN, url, {**params, "RecordingStatus": "absent"}, sig)
    assert not signature_valid(TOKEN, url + "?x=1", params, sig)
    assert not signature_valid("other", url, params, sig)
    assert not signature_valid(TOKEN, url, params, None)
    assert not signature_valid("", url, params, sig)


async def test_verify_signature_reads_token_from_secret_manager_once():
    async with httpx.AsyncClient() as http:
        c = _client(http)
        url = "https://orca.example/x"
        sig = compute_signature(TOKEN, url, {"a": "1"})
        assert await c.verify_signature(url, {"a": "1"}, sig)
        assert await c.verify_signature(url, {"a": "1"}, sig)
        assert c._secrets.reads == 1  # type: ignore[attr-defined]
