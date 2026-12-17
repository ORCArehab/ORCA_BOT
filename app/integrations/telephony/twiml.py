"""TwiML for the bot's call: wait for PIN entry, announce recording, then listen silently."""

from __future__ import annotations

from math import ceil
from xml.sax.saxutils import escape, quoteattr

MAX_PAUSE_SECONDS = 3600


def listen_twiml(*, announcement: str, voice: str, announce_delay_seconds: int,
                 listen_seconds: int) -> str:
    """The call is recorded by the REST ``Record`` parameter; TwiML only keeps it open.
    The call ends at ``TimeLimit`` (or earlier when the meeting hangs up)."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?><Response>']
    if announce_delay_seconds > 0:
        parts.append(f'<Pause length="{int(announce_delay_seconds)}"/>')
    if announcement.strip():
        parts.append(f"<Say voice={quoteattr(voice)}>{escape(announcement.strip())}</Say>")
    remaining = max(0, int(listen_seconds))
    for _ in range(ceil(remaining / MAX_PAUSE_SECONDS)):
        chunk = min(MAX_PAUSE_SECONDS, remaining)
        parts.append(f'<Pause length="{chunk}"/>')
        remaining -= chunk
    parts.append("</Response>")
    return "".join(parts)


def send_digits(template: str, pin: str, *, password: str | None = None,
                password_template: str = "") -> str:
    """Build Twilio ``SendDigits`` ("w" = 0.5 s wait). Only digits, w, # and * survive.
    With ``password`` (RingCentral Video phone password), ``password_template`` is appended."""
    if not pin.isdigit():
        raise ValueError("PIN must be digits only")
    value = template.replace("{pin}", pin)
    if password is not None:
        if not password.isdigit() or "{password}" not in password_template:
            raise ValueError("password must be digits and the template must hold {password}")
        value += password_template.replace("{password}", password)
    if any(ch not in "0123456789wW#*" for ch in value):
        raise ValueError("send-digits template may contain only digits, w, # and *")
    return value
