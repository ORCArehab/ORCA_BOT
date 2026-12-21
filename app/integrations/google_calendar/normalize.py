"""Calendar API ``Event`` JSON -> ``CalendarEvent`` (raw dicts never leave this package)."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

from app.domain.enums import AttendeeResponse, ConferencePlatform
from app.domain.models import CalendarAttendee, CalendarEvent, EventAttachment
from app.integrations.google_common.timeutil import parse_event_time, parse_rfc3339

SYNTHETIC_PROPERTY = "orca_synthetic"
MEET_CODE_RE = re.compile(r"^[a-z]{3}-[a-z]{4}-[a-z]{3}$")
_RESPONSES = {r.value: r for r in AttendeeResponse}


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _attendee(raw: dict[str, Any], bot_email: str | None) -> CalendarAttendee | None:
    email = _str(raw.get("email"))
    if email is None:
        return None
    is_self = bool(raw.get("self")) or (
        bot_email is not None and email.lower() == bot_email.lower()
    )
    return CalendarAttendee(
        email=email.lower(),
        display_name=_str(raw.get("displayName")),
        response_status=_RESPONSES.get(str(raw.get("responseStatus")),
                                       AttendeeResponse.NEEDS_ACTION),
        organizer=bool(raw.get("organizer")),
        is_self=is_self,
        optional=bool(raw.get("optional")),
        resource=bool(raw.get("resource")),
    )


def meeting_code_from_uri(uri: str | None) -> str | None:
    if not uri:
        return None
    parsed = urlparse(uri)
    if parsed.hostname != "meet.google.com":
        return None
    code = parsed.path.strip("/").split("/")[0].lower()
    return code if MEET_CODE_RE.match(code) else None


def _conference(raw: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """-> (meeting_code, meet_uri, conference_id). Only Google Meet conferences count."""
    conf = raw.get("conferenceData")
    hangout_link = _str(raw.get("hangoutLink"))
    if not isinstance(conf, dict):
        link_code = meeting_code_from_uri(hangout_link)
        return (link_code, hangout_link, None) if link_code else (None, None, None)
    solution = conf.get("conferenceSolution") or {}
    sol_type = (solution.get("key") or {}).get("type") if isinstance(solution, dict) else None
    if sol_type not in (None, "hangoutsMeet"):
        return None, None, None  # third-party conferencing (Zoom, Teams, ...)
    conference_id = _str(conf.get("conferenceId"))
    uri: str | None = None
    code: str | None = None
    for ep in conf.get("entryPoints") or []:
        if isinstance(ep, dict) and ep.get("entryPointType") == "video":
            uri = _str(ep.get("uri"))
            code = _str(ep.get("meetingCode")) or meeting_code_from_uri(uri)
            break
    uri = uri or hangout_link
    code = code or meeting_code_from_uri(uri)
    if code is None and conference_id and MEET_CODE_RE.match(conference_id):
        code = conference_id
    if code is None and uri is None:
        return None, None, conference_id
    return (code.lower() if code else None), uri, conference_id


_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
_PIN_RE = re.compile(r"^\d{4,16}$")


def normalize_phone_number(value: str | None) -> str | None:
    """"tel:+1-650-555-0123" / "+1 650-555-0123" -> "+16505550123" (E.164) or None."""
    if not value:
        return None
    raw = value.strip()
    if raw.lower().startswith("tel:"):
        raw = raw[4:]
    raw = raw.split(";", 1)[0].split(",", 1)[0]
    digits = "+" + re.sub(r"\D", "", raw) if raw.startswith("+") else None
    return digits if digits and _E164_RE.match(digits) else None


def _dial_in(raw: dict[str, Any], region: str | None = None) -> tuple[str | None, str | None]:
    """-> (E.164 number, PIN) of a Google Meet phone entry point (preferring ``region``).
    Only Google Meet conferences qualify (third-party conferencing is ignored)."""
    conf = raw.get("conferenceData")
    if not isinstance(conf, dict):
        return None, None
    solution = conf.get("conferenceSolution") or {}
    sol_type = (solution.get("key") or {}).get("type") if isinstance(solution, dict) else None
    if sol_type != "hangoutsMeet":
        return None, None
    candidates: list[tuple[str, str, str | None]] = []
    for ep in conf.get("entryPoints") or []:
        if not isinstance(ep, dict) or ep.get("entryPointType") != "phone":
            continue
        number = normalize_phone_number(_str(ep.get("uri")) or _str(ep.get("label")))
        pin = _str(ep.get("pin")) or _str(ep.get("accessCode")) or _str(ep.get("passcode"))
        pin = re.sub(r"\D", "", pin) if pin else None
        if number and pin and _PIN_RE.match(pin):
            candidates.append((number, pin, _str(ep.get("regionCode"))))
    if not candidates:
        return None, None
    if region:
        for number, pin, code in candidates:
            if code and code.upper() == region.upper():
                return number, pin
    number, pin, _ = candidates[0]
    return number, pin


# --- RingCentral Video (reachable only through phone dial-in) ---------------------------------
# Two sources, both from the (internal) organizer's own invite: the RingCentral Google Calendar
# add-on's conferenceData, or the invite text that RingCentral Video pastes into the
# description/location. Only digits survive; the number must still pass the dial-prefix
# allowlist at dial time, and nothing here is logged or persisted.
_MAX_INVITE_TEXT = 20_000
_TAG_RE = re.compile(r"<[^>]+>")
_RCV_LINK_RE = re.compile(r"https://(?:[a-z0-9-]+\.)*ringcentral\.com/join/\d", re.IGNORECASE)
# One-tap audio link, e.g. "+16504191505,,123456789#" (number, pauses, meeting ID, #).
_ONE_TAP_RE = re.compile(r"(\+\d{8,15}),+(\d{4,16})#")
_RCV_NUMBER_RE = re.compile(r"dial[- ]?in(?: numbers?)?\s*:?\s*(\+\d[\d ().-]{7,22}\d)",
                            re.IGNORECASE)
_RCV_ID_RE = re.compile(r"(?:meeting id|access code)\s*:?\s*(\d[\d -]{2,22}\d)", re.IGNORECASE)
_RCV_PASSWORD_RE = re.compile(
    r"(?:dial[- ]?in password|phone password|password)\s*:?\s*(\d[\d -]{2,22}\d)(?![\w])",
    re.IGNORECASE)


def _digits(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"[\s#-]", "", value)
    return digits if _PIN_RE.match(digits) else None


def _is_rcv_uri(uri: str | None) -> bool:
    host = (urlparse(uri).hostname or "") if uri else ""
    return host == "ringcentral.com" or host.endswith(".ringcentral.com")


def _rcv_conference_data(raw: dict[str, Any], region: str | None
                         ) -> tuple[bool, str | None, str | None, str | None]:
    """-> (is RingCentral Video, number, meeting ID, password) from add-on conferenceData."""
    conf = raw.get("conferenceData")
    if not isinstance(conf, dict):
        return False, None, None, None
    solution = conf.get("conferenceSolution") or {}
    name = _str(solution.get("name")) if isinstance(solution, dict) else None
    entry_points = [ep for ep in conf.get("entryPoints") or [] if isinstance(ep, dict)]
    is_rcv = "ringcentral" in (name or "").lower() or any(
        ep.get("entryPointType") == "video" and _is_rcv_uri(_str(ep.get("uri")))
        for ep in entry_points)
    if not is_rcv:
        return False, None, None, None
    candidates: list[tuple[str, str, str | None, str | None]] = []
    for ep in entry_points:
        if ep.get("entryPointType") != "phone":
            continue
        number = normalize_phone_number(_str(ep.get("uri")) or _str(ep.get("label")))
        meeting_id = (_digits(_str(ep.get("pin"))) or _digits(_str(ep.get("accessCode")))
                      or _digits(_str(ep.get("meetingCode"))))
        password = _digits(_str(ep.get("password"))) or _digits(_str(ep.get("passcode")))
        if number and meeting_id:
            candidates.append((number, meeting_id, password, _str(ep.get("regionCode"))))
    if not candidates:
        return True, None, None, None
    chosen = candidates[0]
    if region:
        chosen = next((c for c in candidates if c[3] and c[3].upper() == region.upper()), chosen)
    return True, chosen[0], chosen[1], chosen[2]


def _rcv_invite_text(raw: dict[str, Any]) -> tuple[bool, str | None, str | None, str | None]:
    """-> (is RingCentral Video, number, meeting ID, password) from the invite text."""
    parts = [_str(raw.get("description")), _str(raw.get("location"))]
    text = html.unescape(_TAG_RE.sub("\n", "\n".join(p for p in parts if p)))[:_MAX_INVITE_TEXT]
    if not _RCV_LINK_RE.search(text):
        return False, None, None, None
    number: str | None = None
    meeting_id: str | None = None
    tap = _ONE_TAP_RE.search(text)
    if tap:
        number, meeting_id = normalize_phone_number(tap.group(1)), _digits(tap.group(2))
    if number is None or meeting_id is None:
        num_match, id_match = _RCV_NUMBER_RE.search(text), _RCV_ID_RE.search(text)
        number = normalize_phone_number(num_match.group(1)) if num_match else None
        meeting_id = _digits(id_match.group(1)) if id_match else None
    pw_match = _RCV_PASSWORD_RE.search(text)
    password = _digits(pw_match.group(1)) if pw_match else None
    if number is None or meeting_id is None:
        return True, None, None, None
    return True, number, meeting_id, password


def _ringcentral_video(raw: dict[str, Any], region: str | None
                       ) -> tuple[bool, str | None, str | None, str | None]:
    found, number, meeting_id, password = _rcv_conference_data(raw, region)
    if found and number and meeting_id:
        return found, number, meeting_id, password
    text_found, number, meeting_id, password = _rcv_invite_text(raw)
    return found or text_found, number, meeting_id, password


def _attachments(raw: dict[str, Any]) -> tuple[EventAttachment, ...]:
    out: list[EventAttachment] = []
    for a in raw.get("attachments") or []:
        if not isinstance(a, dict):
            continue
        out.append(EventAttachment(
            file_id=_str(a.get("fileId")),
            title=_str(a.get("title")),
            mime_type=_str(a.get("mimeType")),
            file_url=_str(a.get("fileUrl")),
        ))
    return tuple(out)


def _is_synthetic(raw: dict[str, Any]) -> bool:
    """True when ``orca_synthetic=true`` is a shared OR private extended property.

    Private extended properties exist only on the calendar copy they were written to, so a
    marker the organizer sets privately never reaches the bot's copy of the event. Shared
    properties are copied to every attendee's calendar: that is how a test organizer marks a
    meeting synthetic. Private is still honoured (e.g. set on the bot's own copy).
    """
    ext = raw.get("extendedProperties")
    if not isinstance(ext, dict):
        return False
    for scope in ("shared", "private"):
        props = ext.get(scope)
        if isinstance(props, dict) and (
            str(props.get(SYNTHETIC_PROPERTY, "")).strip().lower() == "true"
        ):
            return True
    return False


def normalize_event(raw: dict[str, Any], *, bot_email: str | None = None) -> CalendarEvent:
    """Normalize one Calendar ``Event`` resource (incl. sparse cancelled tombstones)."""
    event_id = str(raw["id"])
    original = raw.get("originalStartTime")
    attendees = tuple(
        a for a in (_attendee(x, bot_email) for x in raw.get("attendees") or []
                    if isinstance(x, dict))
        if a is not None
    )
    code, uri, conference_id = _conference(raw)
    dial_number, dial_pin = _dial_in(raw, "US")
    dial_password: str | None = None
    platform: ConferencePlatform | None = None
    if code or uri:
        platform = ConferencePlatform.GOOGLE_MEET
    else:  # no Meet link: a RingCentral Video meeting is joined by phone only
        is_rcv, dial_number, dial_pin, dial_password = _ringcentral_video(raw, "US")
        platform = ConferencePlatform.RINGCENTRAL_VIDEO if is_rcv else None
    organizer_raw = raw.get("organizer")
    creator_raw = raw.get("creator")
    organizer: dict[str, Any] = organizer_raw if isinstance(organizer_raw, dict) else {}
    creator: dict[str, Any] = creator_raw if isinstance(creator_raw, dict) else {}
    try:
        sequence = int(raw.get("sequence") or 0)
    except (TypeError, ValueError):
        sequence = 0
    org_email = _str(organizer.get("email"))
    creator_email = _str(creator.get("email"))
    return CalendarEvent(
        event_id=event_id,
        ical_uid=_str(raw.get("iCalUID")) or event_id,
        recurring_event_id=_str(raw.get("recurringEventId")),
        original_start_time=parse_event_time(original),
        status=_str(raw.get("status")) or "confirmed",
        summary=_str(raw.get("summary")),
        organizer_email=org_email.lower() if org_email else None,
        creator_email=creator_email.lower() if creator_email else None,
        start=parse_event_time(raw.get("start")),
        end=parse_event_time(raw.get("end")),
        attendees=attendees,
        meeting_code=code,
        meet_uri=uri,
        conference_id=conference_id,
        conference_platform=platform,
        dial_in_number=dial_number,
        dial_in_pin=dial_pin,
        dial_in_password=dial_password,
        attachments=_attachments(raw),
        updated=parse_rfc3339(raw.get("updated")),
        sequence=sequence,
        is_synthetic=_is_synthetic(raw),
    )
