"""``build_telephony`` -> ``TelephonyBundle`` (MOCK: in-memory fakes; else real or disabled).

Real adapters are built only when ``settings.phone_dialin_enabled`` AND the mode allows
``join_by_phone``; otherwise every side-effecting call raises ``ModeViolation`` (defence in
depth: the job handlers check the same conditions first).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import httpx

from app.core.config import Settings
from app.core.exceptions import ModeViolation
from app.domain.enums import OperatingMode
from app.domain.models import SpeechJob, SpeechJobStatus, TranscriptSegment
from app.domain.modes import capabilities_for
from app.domain.ports import Clock, SecretProvider, SpeechTranscriber, TelephonyClient
from app.integrations.telephony.mock import MockSpeech, MockTelephony


@dataclass(frozen=True, slots=True)
class TelephonyBundle:
    telephony: TelephonyClient
    speech: SpeechTranscriber


class DisabledTelephony:
    provider = "disabled"

    async def place_call(self, **_: object) -> str:
        raise ModeViolation("phone dial-in is disabled")

    async def hang_up(self, call_sid: str) -> None:
        raise ModeViolation("phone dial-in is disabled")

    async def download_recording(self, recording_sid: str) -> tuple[bytes, str]:
        raise ModeViolation("phone dial-in is disabled")

    async def delete_recording(self, recording_sid: str) -> None:
        raise ModeViolation("phone dial-in is disabled")

    async def verify_signature(self, url: str, params: dict[str, str],
                               signature: str | None) -> bool:
        return False


class DisabledSpeech:
    async def submit(self, *, object_name: str, audio: bytes, content_type: str) -> SpeechJob:
        raise ModeViolation("phone dial-in is disabled")

    async def submit_uri(self, *, audio_uri: str, object_name: str) -> SpeechJob:
        raise ModeViolation("phone dial-in is disabled")

    async def poll(self, operation_name: str) -> SpeechJobStatus:
        raise ModeViolation("phone dial-in is disabled")

    async def load_segments(self, result_uri: str, *, started_at: datetime | None
                            ) -> tuple[TranscriptSegment, ...]:
        raise ModeViolation("phone dial-in is disabled")

    async def delete(self, uri: str) -> None:
        raise ModeViolation("phone dial-in is disabled")


def build_telephony(settings: Settings, *, secrets: SecretProvider, clock: Clock,
                    http: httpx.AsyncClient) -> TelephonyBundle:
    if settings.mode == OperatingMode.MOCK:
        return TelephonyBundle(telephony=MockTelephony(), speech=MockSpeech())
    if not (settings.phone_dialin_enabled and capabilities_for(settings.mode).join_by_phone):
        return TelephonyBundle(telephony=DisabledTelephony(), speech=DisabledSpeech())

    from app.integrations.google_chat.auth import AdcChatAppCredentials
    from app.integrations.google_common.client import GoogleApiClient
    from app.integrations.telephony.speech import CLOUD_PLATFORM_SCOPE, GoogleSpeechTranscriber

    adc_api = GoogleApiClient(http, AdcChatAppCredentials((CLOUD_PLATFORM_SCOPE,), clock=clock))
    telephony: TelephonyClient
    if settings.phone_provider == "ringcentral":
        from app.integrations.telephony.ringcentral import (
            PubSubPublisher,
            RingCentralTelephonyClient,
        )

        telephony = RingCentralTelephonyClient(
            publish=PubSubPublisher(adc_api, settings.ringcentral_command_topic), clock=clock,
            announcement=settings.phone_announcement,
            announce_delay_seconds=settings.phone_announce_delay_seconds,
            command_ttl_seconds=settings.ringcentral_command_ttl_seconds)
    else:
        from app.integrations.telephony.twilio import TwilioTelephonyClient

        telephony = TwilioTelephonyClient(
            http=http, secrets=secrets, account_sid=settings.twilio_account_sid,
            auth_token_secret_name=settings.twilio_auth_token_secret_name,
            from_number=settings.twilio_from_number, api_base=settings.twilio_api_base)
    speech = GoogleSpeechTranscriber(
        adc_api, project=settings.effective_speech_project,
        location=settings.speech_location, model=settings.speech_model,
        language_codes=list(settings.speech_language_codes),
        bucket=settings.transcription_bucket, diarization=settings.speech_diarization,
        min_speakers=settings.speech_min_speakers, max_speakers=settings.speech_max_speakers)
    return TelephonyBundle(telephony=telephony, speech=speech)
