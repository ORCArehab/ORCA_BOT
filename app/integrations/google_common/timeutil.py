"""RFC 3339 helpers for Google API timestamps."""

from __future__ import annotations

from datetime import UTC, date, datetime


def parse_rfc3339(value: object) -> datetime | None:
    """Parse an RFC 3339 timestamp (``Z`` / offset / fractional seconds up to ns) to UTC."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python handles up to 6 fractional digits; Google may send 9 (nanoseconds).
    if "." in text:
        head, _, rest = text.partition(".")
        frac = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            frac += rest[i]
            i += 1
        text = f"{head}.{frac[:6].ljust(6, '0')}{rest[i:]}" if frac else head + rest[i:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_event_time(obj: object) -> datetime | None:
    """Calendar ``EventDateTime``: ``{dateTime}`` or all-day ``{date}`` (-> 00:00 UTC)."""
    if not isinstance(obj, dict):
        return None
    if obj.get("dateTime"):
        return parse_rfc3339(obj["dateTime"])
    raw = obj.get("date")
    if isinstance(raw, str):
        try:
            d = date.fromisoformat(raw)
        except ValueError:
            return None
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    return None


def format_rfc3339(dt: datetime) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (accepted by Calendar + Meet filters)."""
    if dt.tzinfo is None:
        raise ValueError("timezone-aware datetime required")
    u = dt.astimezone(UTC)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + f"{u.microsecond // 1000:03d}Z"
