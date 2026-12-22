"""Twilio Programmable Voice adapter (REST, no SDK) + callback signature validation.

Privacy rules: the dialed number, the DTMF string (meeting PIN), TwiML and recording audio
are never logged. Only call/recording SIDs, HTTP status and error classes are logged.

Request signing (https://www.twilio.com/docs/usage/webhooks/webhooks-security): Twilio signs
``url + concat(sorted(key + value))`` of the POST form parameters with HMAC-SHA1 using the
account auth token, base64-encoded, in ``X-Twilio-Signature``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from collections.abc import Mapping
from urllib.parse import urlencode

import httpx

from app.core.exceptions import (
    ExternalServiceError,
    PermanentExternalError,
    RateLimited,
    TelephonyOutcomeUnknown,
)
from app.domain.ports import SecretProvider

logger = logging.getLogger(__name__)

API_VERSION = "2010-04-01"
_SID_RE = re.compile(r"^[A-Z]{2}[0-9a-f]{32}$")
_AUDIO_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav"}


def compute_signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    data = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def signature_valid(auth_token: str, url: str, params: Mapping[str, str],
                    signature: str | None) -> bool:
    if not signature or not auth_token:
        return False
    expected = compute_signature(auth_token, url, params)
    return hmac.compare_digest(expected.encode("ascii"), signature.strip().encode("ascii"))


def check_sid(value: str, prefix: str) -> str:
    """Twilio SIDs are 2 letters + 32 hex chars. Validated before use in URL paths."""
    if not _SID_RE.match(value or "") or not value.startswith(prefix):
        raise PermanentExternalError(f"invalid Twilio {prefix} identifier")
    return value


class TwilioTelephonyClient:
    """Implements ``app.domain.ports.TelephonyClient``."""

    provider = "twilio"

    def __init__(self, *, http: httpx.AsyncClient, secrets: SecretProvider, account_sid: str,
                 auth_token_secret_name: str, from_number: str,
                 api_base: str = "https://api.twilio.com",
                 timeout: float = 20.0, audio_format: str = "mp3") -> None:
        check_sid(account_sid, "AC")
        self._http = http
        self._secrets = secrets
        self._account_sid = account_sid
        self._secret_name = auth_token_secret_name
        self._from = from_number
        self._base = api_base.rstrip("/")
        self._timeout = timeout
        self._audio_format = audio_format if audio_format in _AUDIO_TYPES else "mp3"
        self._token: str | None = None

    # ------------------------------------------------------------------ helpers
    async def _auth(self) -> tuple[str, str]:
        if self._token is None:
            self._token = (await self._secrets.get_secret(self._secret_name)).strip()
        return self._account_sid, self._token

    def _url(self, path: str) -> str:
        return f"{self._base}/{API_VERSION}/Accounts/{self._account_sid}/{path}"

    async def _request(self, method: str, path: str, *,
                       data: list[tuple[str, str]] | None = None,
                       ok: tuple[int, ...] = (200, 201, 204)) -> httpx.Response:
        try:
            # Repeated keys (e.g. StatusCallbackEvent) need an explicit form encoding.
            body = urlencode(data).encode("ascii") if data is not None else None
            headers = ({"Content-Type": "application/x-www-form-urlencoded"}
                       if body is not None else None)
            response = await self._http.request(method, self._url(path), content=body,
                                                headers=headers, auth=await self._auth(),
                                                timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise _Timeout(f"Twilio {method} timed out") from exc
        except httpx.TransportError as exc:
            raise ExternalServiceError(f"Twilio transport error: {type(exc).__name__}") from exc
        status = response.status_code
        if status in ok:
            return response
        logger.info("twilio_api_error", extra={"method": method, "status": status})
        if status == 401:
            self._token = None
            raise PermanentExternalError("Twilio rejected the credentials")
        if status == 429:
            raise RateLimited("Twilio rate limited")
        if status >= 500:
            raise ExternalServiceError(f"Twilio HTTP {status}")
        raise PermanentExternalError(f"Twilio HTTP {status}")

    # ------------------------------------------------------------------ port
    async def place_call(self, *, to: str, send_digits: str, twiml: str,
                         time_limit_seconds: int, status_callback: str,
                         recording_callback: str, call_key: str | None = None) -> str:
        data = [
            ("To", to), ("From", self._from), ("Twiml", twiml), ("SendDigits", send_digits),
            ("TimeLimit", str(int(time_limit_seconds))),
            ("Record", "true"), ("RecordingChannels", "mono"), ("Trim", "do-not-trim"),
            ("RecordingStatusCallback", recording_callback),
            ("RecordingStatusCallbackMethod", "POST"),
            ("RecordingStatusCallbackEvent", "completed"),
            ("RecordingStatusCallbackEvent", "absent"),
            ("StatusCallback", status_callback), ("StatusCallbackMethod", "POST"),
            ("StatusCallbackEvent", "answered"), ("StatusCallbackEvent", "completed"),
        ]
        try:
            response = await self._request("POST", "Calls.json", data=data, ok=(200, 201))
        except _Timeout as exc:
            # The call may exist: never retried (a second call would join twice).
            raise TelephonyOutcomeUnknown("Twilio call request timed out") from exc
        sid = str(response.json().get("sid") or "")
        check_sid(sid, "CA")
        logger.info("twilio_call_created", extra={"call_sid": sid})
        return sid

    async def hang_up(self, call_sid: str) -> None:
        check_sid(call_sid, "CA")
        try:
            await self._request("POST", f"Calls/{call_sid}.json",
                                data=[("Status", "completed")])
        except _Timeout as exc:
            raise ExternalServiceError("Twilio hang-up timed out") from exc

    async def download_recording(self, recording_sid: str) -> tuple[bytes, str]:
        check_sid(recording_sid, "RE")
        try:
            response = await self._request(
                "GET", f"Recordings/{recording_sid}.{self._audio_format}", ok=(200,))
        except _Timeout as exc:
            raise ExternalServiceError("Twilio recording download timed out") from exc
        return response.content, _AUDIO_TYPES[self._audio_format]

    async def delete_recording(self, recording_sid: str) -> None:
        check_sid(recording_sid, "RE")
        try:
            await self._request("DELETE", f"Recordings/{recording_sid}.json",
                                ok=(200, 204, 404))
        except _Timeout as exc:
            raise ExternalServiceError("Twilio recording delete timed out") from exc
        logger.info("twilio_recording_deleted", extra={"recording_sid": recording_sid})

    async def verify_signature(self, url: str, params: dict[str, str],
                               signature: str | None) -> bool:
        _, token = await self._auth()
        return signature_valid(token, url, params, signature)


class _Timeout(ExternalServiceError):
    code = "TWILIO_TIMEOUT"
