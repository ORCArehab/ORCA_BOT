"""Dial-in extraction from Calendar conferenceData, TwiML and DTMF construction, settings."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.integrations.google_calendar.normalize import normalize_event, normalize_phone_number
from app.integrations.telephony.twiml import MAX_PAUSE_SECONDS, listen_twiml, send_digits


def _event(entry_points: list[dict[str, Any]], solution: str = "hangoutsMeet") -> dict[str, Any]:
    return {"id": "e1", "status": "confirmed", "summary": "Synthetic",
            "start": {"dateTime": "2026-12-16T09:00:00-08:00"},
            "end": {"dateTime": "2026-12-16T09:30:00-08:00"},
            "conferenceData": {"conferenceSolution": {"key": {"type": solution}},
                               "entryPoints": [
                                   {"entryPointType": "video",
                                    "uri": "https://meet.google.com/abc-defg-hij"},
                                   *entry_points]}}


def test_prefers_region_and_normalizes_e164():
    ev = normalize_event(_event([
        {"entryPointType": "phone", "uri": "tel:+44-20-7946-0000", "pin": "111222333",
         "regionCode": "GB"},
        {"entryPointType": "phone", "uri": "tel:+1-650-555-0199", "pin": "918 273 645#",
         "regionCode": "US"}]))
    assert (ev.dial_in_number, ev.dial_in_pin) == ("+16505550199", "918273645")


@pytest.mark.parametrize("eps", [
    [],
    [{"entryPointType": "phone", "uri": "tel:+1-650-555-0199"}],  # no PIN
    [{"entryPointType": "phone", "uri": "tel:6505550199", "pin": "123456"}],  # not E.164
    [{"entryPointType": "more", "uri": "https://tel.meet/abc", "pin": "123456"}],
    [{"entryPointType": "phone", "uri": "tel:+1-650-555-0199", "pin": "12"}],  # too short
])
def test_missing_or_invalid_dial_in_is_ignored(eps):
    ev = normalize_event(_event(eps))
    assert ev.dial_in_number is None
    assert ev.dial_in_pin is None


def test_third_party_conferencing_never_dialed():
    ev = normalize_event(_event([{"entryPointType": "phone", "uri": "tel:+1-900-555-0100",
                                  "pin": "123456", "regionCode": "US"}], solution="addOn"))
    assert ev.dial_in_number is None


def test_phone_normalization_edge_cases():
    assert normalize_phone_number("tel:+1-650-555-0199;ext=2") == "+16505550199"
    assert normalize_phone_number("+1 (650) 555-0199") == "+16505550199"
    assert normalize_phone_number("tel:+0123") is None
    assert normalize_phone_number(None) is None


def test_twiml_escapes_announcement_and_chunks_pauses():
    xml = listen_twiml(announcement='Hi <b>&"you"', voice="Polly.Joanna",
                       announce_delay_seconds=8, listen_seconds=MAX_PAUSE_SECONDS * 2 + 5)
    assert "<b>" not in xml
    assert "&lt;b&gt;&amp;" in xml
    assert xml.count('<Pause length="3600"/>') == 2
    assert '<Pause length="5"/>' in xml
    assert xml.startswith('<?xml')
    assert xml.endswith("</Response>")
    assert '<Pause length="8"/><Say voice="Polly.Joanna">' in xml


def test_send_digits_only_allows_dtmf():
    assert send_digits("wwww{pin}#", "918273645") == "wwww918273645#"
    with pytest.raises(ValueError):
        send_digits("{pin}#", "12a4")
    with pytest.raises(ValueError):
        send_digits("{pin}#X", "1234")


def test_settings_require_provider_config_and_bucket_outside_mock():
    with pytest.raises(ValueError, match="ORCA_TWILIO_ACCOUNT_SID"):
        Settings(_env_file=None, mode="READ_ONLY", environment="staging",
                 phone_dialin_enabled=True, phone_provider="twilio")
    with pytest.raises(ValueError, match=r"ORCA_RINGCENTRAL_COMMAND_TOPIC.*AGENT_SERVICE_ACCOUNT"):
        Settings(_env_file=None, mode="READ_ONLY", environment="staging",
                 phone_dialin_enabled=True, transcription_bucket="b-transcripts")
    rc = {"mode": "READ_ONLY", "environment": "staging", "phone_dialin_enabled": True,
          "transcription_bucket": "b-transcripts",
          "ringcentral_agent_service_account": "agent@p.iam.gserviceaccount.com"}
    with pytest.raises(ValueError, match="projects/<p>/topics/<t>"):
        Settings(_env_file=None, ringcentral_command_topic="phone-commands", **rc)
    ok_rc = Settings(_env_file=None,
                     ringcentral_command_topic="projects/orca-ai-staging/topics/orca-phone", **rc)
    assert ok_rc.phone_provider == "ringcentral"
    assert not ok_rc.twilio_account_sid
    ok = Settings(_env_file=None, mode="MOCK", phone_dialin_enabled=True)
    assert ok.phone_dialin_sensitivities == ["STANDARD", "CONFIDENTIAL"]
    s = Settings(_env_file=None, phone_dialin_sensitivities="STANDARD,CLINICAL",
                 phone_dialin_allowed_prefixes="+1,+44")
    assert s.phone_dialin_allowed_prefixes == ["+1", "+44"]
    assert [str(x) for x in s.phone_dialin_sensitivities] == ["STANDARD", "CLINICAL"]


# --- RingCentral Video ------------------------------------------------------------------------

def _rcv_event(**fields: Any) -> dict[str, Any]:
    return {"id": "e2", "status": "confirmed", "summary": "Synthetic",
            "start": {"dateTime": "2026-12-16T09:00:00-08:00"},
            "end": {"dateTime": "2026-12-16T09:30:00-08:00"}, **fields}


def test_rcv_add_on_conference_data():
    ev = normalize_event(_rcv_event(conferenceData={
        "conferenceSolution": {"key": {"type": "addOn"}, "name": "RingCentral Video"},
        "entryPoints": [
            {"entryPointType": "video", "uri": "https://v.ringcentral.com/join/148302957"},
            {"entryPointType": "phone", "uri": "tel:+44-20-3051-2874", "accessCode": "148302957",
             "regionCode": "GB"},
            {"entryPointType": "phone", "uri": "tel:+1-650-419-1505", "accessCode": "148 302 957",
             "password": "60417283", "regionCode": "US"}]}))
    assert ev.conference_platform == "ringcentral_video"
    assert ev.meeting_code is None
    assert (ev.dial_in_number, ev.dial_in_pin, ev.dial_in_password) == (
        "+16504191505", "148302957", "60417283")


def test_rcv_invite_text_labeled_fields_and_html():
    ev = normalize_event(_rcv_event(
        location="https://v.ringcentral.com/join/148302957",
        description="Dial-in number: +1 (650) 419-1505<br>Meeting ID: 148-302-957<br>"
                    "Dial-in password: 6041 7283<br>Thanks"))
    assert ev.conference_platform == "ringcentral_video"
    assert (ev.dial_in_number, ev.dial_in_pin, ev.dial_in_password) == (
        "+16504191505", "148302957", "60417283")


def test_rcv_text_password_must_be_numeric_and_link_is_required():
    ev = normalize_event(_rcv_event(description=(
        "https://v.ringcentral.com/join/148302957 +16504191505,,148302957# Password: hunter2")))
    assert (ev.dial_in_number, ev.dial_in_pin, ev.dial_in_password) == (
        "+16504191505", "148302957", None)
    # Same numbers without a RingCentral Video link: not a conference, never dialed.
    ev = normalize_event(_rcv_event(description="Call +16504191505,,148302957# at noon"))
    assert ev.conference_platform is None
    assert ev.dial_in_number is None
    # Lookalike host is not RingCentral.
    ev = normalize_event(_rcv_event(
        description="https://v.ringcentral.com.evil.example/join/1 +16504191505,,148302957#"))
    assert ev.conference_platform is None


def test_rcv_without_dial_in_is_recognized_but_not_dialable():
    ev = normalize_event(_rcv_event(description="Join: https://v.ringcentral.com/join/148302957"))
    assert ev.conference_platform == "ringcentral_video"
    assert ev.dial_in_number is None


def test_meet_link_wins_over_rcv_text():
    raw = _event([{"entryPointType": "phone", "uri": "tel:+1-650-555-0199", "pin": "123456",
                   "regionCode": "US"}])
    raw["description"] = "https://v.ringcentral.com/join/148302957 +16504191505,,148302957#"
    ev = normalize_event(raw)
    assert ev.conference_platform == "google_meet"
    assert (ev.dial_in_number, ev.dial_in_pin, ev.dial_in_password) == (
        "+16505550199", "123456", None)


def test_rcv_send_digits_appends_password():
    assert send_digits("ww{pin}#ww#", "148302957", password="60417283",
                       password_template="ww{password}#") == "ww148302957#ww#ww60417283#"
    with pytest.raises(ValueError):
        send_digits("{pin}#", "123456", password="12ab", password_template="{password}#")
