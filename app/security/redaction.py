"""Recursive redaction of sensitive values for logs and audit details.

Two complementary layers:

1. **Key-based**: values stored under sensitive keys (credentials, content-bearing keys such
   as ``transcript``/``text``/``body``/``prompt``/``summary``) are replaced wholesale with
   ``[REDACTED]`` regardless of their type.
2. **Pattern-based**: every string that survives layer 1 is scrubbed of bearer tokens, JWTs,
   Google OAuth access/refresh tokens, API keys, PEM private keys, credential-bearing URL
   query parameters, US SSN / phone numbers, labelled DOB / MRN values, and e-mail addresses
   (partially masked: ``a***@orcarehab.com``).

``redact`` is total: it accepts any value, never raises, never mutates its input, and is
cycle- and depth-safe. Unknown objects are converted to a (scrubbed) string so that a later
``str()`` in a formatter cannot leak their contents.

Pattern scrubbing is a *defence in depth* net, not a guarantee: free-text PHI (names,
diagnoses) cannot be reliably detected by regex. The primary control is to never pass
transcript / summary / prompt content to loggers at all.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import PurePath
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, SecretBytes, SecretStr

REDACTED: Final = "[REDACTED]"
_MAX_DEPTH: Final = 25
_MAX_STRING: Final = 20_000  # longer strings are truncated after scrubbing

# ---------------------------------------------------------------------------------------------
# Key classification
# ---------------------------------------------------------------------------------------------

# Exact (normalized) key names whose values are always removed.
_SENSITIVE_EXACT_KEYS: Final[frozenset[str]] = frozenset(
    {
        # credentials
        "token", "tokens", "access_token", "refresh_token", "id_token", "sync_token",
        "next_sync_token", "page_token", "next_page_token", "channel_token",
        "x_goog_channel_token", "x_goog_iap_jwt_assertion", "assertion", "jwt",
        "secret", "client_secret", "password", "passwd", "pwd", "passphrase",
        "authorization", "proxy_authorization", "auth", "api_key", "apikey", "x_api_key",
        "cookie", "cookies", "set_cookie", "session", "session_id", "credential",
        "credentials", "private_key", "private_key_id", "signature", "otp",
        "database_url", "dsn", "connection_string",
        # meeting-entry secrets (phone dial-in)
        "pin", "dial_in_pin", "send_digits", "senddigits", "access_code", "passcode",
        "dial_in_number", "dial_in_password",
        # content (meeting data / AI I/O / message bodies)
        "content", "contents", "transcript", "transcript_text", "transcripts", "segments",
        "entries", "text", "body", "html", "html_body", "text_body", "raw", "raw_body",
        "prompt", "system_prompt", "user_content", "messages", "completion", "output",
        "summary", "executive_summary", "analysis", "notes", "quote", "description",
        "message_text", "argument_text", "formatted_text", "cards_v2", "payload_data",
    }
)

# Substring markers: a key containing one of these (as a ``_``-delimited word) is sensitive.
_SENSITIVE_KEY_WORD_RE: Final = re.compile(
    r"(?:^|_)(?:token|secret|password|passwd|authorization|cookie|apikey|api_key|"
    r"credential|credentials|private_key|transcript|prompt|jwt|bearer)(?:$|_)"
)


def _normalize_key(key: object) -> str:
    text = str(key).strip().lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def is_sensitive_key(key: object) -> bool:
    """True when values stored under ``key`` must never be logged."""
    try:
        norm = _normalize_key(key)
    except Exception:  # pragma: no cover - str() of a hostile key object
        return True
    if norm in _SENSITIVE_EXACT_KEYS:
        return True
    return bool(_SENSITIVE_KEY_WORD_RE.search(norm))


# ---------------------------------------------------------------------------------------------
# String patterns (order matters: most specific first)
# ---------------------------------------------------------------------------------------------

_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Exception text that embeds DATA (tracebacks via logger.exception / exc_info):
    # pydantic ValidationError ``input_value=...`` and SQLAlchemy ``[parameters: ...]``.
    (
        re.compile(r"input_value=.*?(?=, input_type=|\n|$)", re.DOTALL),
        "input_value=[REDACTED]",
    ),
    (
        re.compile(r"\[parameters: .*?\](?=\s*(?:\n|\(Background|$))", re.DOTALL),
        "[parameters: [REDACTED]]",
    ),
    # PEM private keys (service-account JSON etc.)
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # JSON-ish "key": "value" pairs for credential keys inside free text
    (
        re.compile(
            r"""(?i)(["']?(?:access_token|refresh_token|id_token|client_secret|api_key|"""
            r"""password|private_key|token|secret)["']?\s*[:=]\s*)(["']?)[^"',\s}&]+\2"""
        ),
        r"\1\2[REDACTED]\2",
    ),
    # HTTP auth schemes
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 [REDACTED]"),
    # JWT / JWS (header.payload.signature, base64url, header starts with eyJ)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
        "[REDACTED_JWT]",
    ),
    # Google OAuth access tokens and refresh tokens
    (re.compile(r"\bya29\.[0-9A-Za-z\-_.]+"), "[REDACTED_GOOGLE_TOKEN]"),
    (re.compile(r"(?<![\w/])1//[0-9A-Za-z\-_]{16,}"), "[REDACTED_GOOGLE_TOKEN]"),
    # Google OAuth client secret
    (re.compile(r"\bGOCSPX-[0-9A-Za-z\-_]{10,}"), "[REDACTED_API_KEY]"),
    # Provider API keys: OpenAI (sk-, sk-proj-), Anthropic (sk-ant-), Google (AIza...)
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}"), "[REDACTED_API_KEY]"),
    # Credential-bearing URL query parameters
    (
        re.compile(
            r"(?i)([?&](?:access_token|refresh_token|id_token|token|key|api_key|sig|signature"
            r"|code|client_secret|password)=)[^&#\s]+"
        ),
        r"\1[REDACTED]",
    ),
    # Labelled medical record numbers / patient ids
    (
        re.compile(
            r"(?i)\b(mrn|medical\s+record(?:\s+(?:number|no\.?|#))?|patient\s+(?:id|number|#)"
            r"|chart\s+(?:number|no\.?|#))\s*[:#]?\s*[A-Za-z0-9][A-Za-z0-9\-]{3,}"
        ),
        r"\1 [REDACTED_MRN]",
    ),
    # Labelled dates of birth
    (
        re.compile(
            r"(?i)\b(dob|d\.o\.b\.?|date\s+of\s+birth|birth\s*date|born\s+on)\s*[:#]?\s*"
            r"(?:\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}"
            r"|\d{1,2}\s+[A-Za-z]{3,9}\.?\s+\d{4})"
        ),
        r"\1 [REDACTED_DOB]",
    ),
    # US Social Security numbers
    (re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])"), "[REDACTED_SSN]"),
    (re.compile(r"(?i)\b(ssn|social\s+security(?:\s+number)?)\s*[:#]?\s*\d{9}\b"),
     r"\1 [REDACTED_SSN]"),
    # US phone numbers: (555) 123-4567, 555-123-4567, 555.123.4567, +1 555 123 4567
    (
        re.compile(
            r"(?<![\w-])(?:\+?1[\s.\-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}(?![\w-])"
        ),
        "[REDACTED_PHONE]",
    ),
)

_EMAIL_RE: Final = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9._%+\-]+)@([A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+)"
)


def _mask_email(match: re.Match[str]) -> str:
    local, domain = match.group(1), match.group(2)
    return f"{local[:1]}***@{domain}"


def scrub_text(text: str, *, mask_emails: bool = True) -> str:
    """Apply pattern scrubbing to one string. Never raises."""
    try:
        out = text
        for pattern, replacement in _PATTERNS:
            out = pattern.sub(replacement, out)
        if mask_emails:
            out = _EMAIL_RE.sub(_mask_email, out)
        if len(out) > _MAX_STRING:
            out = out[:_MAX_STRING] + "...[TRUNCATED]"
        return out
    except Exception:  # pragma: no cover - defensive
        return REDACTED


# ---------------------------------------------------------------------------------------------
# Recursive redaction
# ---------------------------------------------------------------------------------------------

_PASSTHROUGH_TYPES: Final = (bool, int, float, Decimal, datetime, date, time, timedelta, UUID)


def _redact(value: Any, depth: int, seen: set[int], mask_emails: bool) -> Any:
    if value is None or isinstance(value, _PASSTHROUGH_TYPES):
        return value
    if isinstance(value, Enum):
        return value
    if isinstance(value, str):
        return scrub_text(value, mask_emails=mask_emails)
    if isinstance(value, SecretStr | SecretBytes):
        return REDACTED
    if isinstance(value, bytes | bytearray | memoryview):
        return f"[BYTES len={len(value)}]"
    if isinstance(value, PurePath):
        return scrub_text(str(value), mask_emails=mask_emails)
    if depth >= _MAX_DEPTH:
        return "[MAX_DEPTH]"

    obj_id = id(value)
    if obj_id in seen:
        return "[CYCLE]"

    if isinstance(value, BaseModel):
        seen.add(obj_id)
        try:
            return _redact(value.model_dump(mode="python"), depth + 1, seen, mask_emails)
        finally:
            seen.discard(obj_id)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        seen.add(obj_id)
        try:
            data = {f.name: getattr(value, f.name, None) for f in dataclasses.fields(value)}
            return _redact(data, depth + 1, seen, mask_emails)
        finally:
            seen.discard(obj_id)
    if isinstance(value, Mapping):
        seen.add(obj_id)
        try:
            result: dict[Any, Any] = {}
            for k, v in value.items():
                safe_key = k if isinstance(k, str | int | float | bool | Enum | UUID) else str(k)
                if isinstance(safe_key, str):
                    safe_key = scrub_text(safe_key, mask_emails=mask_emails)
                if is_sensitive_key(k):
                    result[safe_key] = REDACTED if v not in (None, "") else v
                else:
                    result[safe_key] = _redact(v, depth + 1, seen, mask_emails)
            return result
        finally:
            seen.discard(obj_id)
    if isinstance(value, list | tuple | set | frozenset):
        seen.add(obj_id)
        try:
            items = [_redact(v, depth + 1, seen, mask_emails) for v in value]
        finally:
            seen.discard(obj_id)
        if isinstance(value, tuple):
            return tuple(items)
        if isinstance(value, set | frozenset):
            # Redacted items may be unhashable (dicts); a list is the safe representation.
            return items
        return items
    if isinstance(value, BaseException):
        return scrub_text(f"{type(value).__name__}: {value}", mask_emails=mask_emails)
    # Unknown object: stringify (scrubbed) so a later str() cannot leak raw content.
    try:
        text = str(value)
    except Exception:
        return f"[UNREPRESENTABLE {type(value).__name__}]"
    return scrub_text(text, mask_emails=mask_emails)


def redact(value: Any, *, mask_emails: bool = True) -> Any:
    """Return a redacted deep copy of ``value``. Safe for any type; never raises.

    ``mask_emails=False`` keeps e-mail addresses intact (used for access-controlled audit
    details where accountability requires the identity); all other scrubbing still applies.
    """
    try:
        return _redact(value, 0, set(), mask_emails)
    except Exception:  # pragma: no cover - last-resort guard
        return "[REDACTION_ERROR]"


class Redactor:
    """``app.domain.ports.Redactor`` implementation."""

    def __init__(self, *, mask_emails: bool = True) -> None:
        self._mask_emails = mask_emails

    def redact(self, value: Any) -> Any:
        return redact(value, mask_emails=self._mask_emails)


# Standard LogRecord attributes that are not user-supplied ``extra`` fields.
_STD_LOG_ATTRS: Final[frozenset[str]] = frozenset(
    vars(logging.LogRecord("x", logging.INFO, "x", 0, "x", None, None))
) | {"message", "asctime", "taskName"}


class RedactingFilter(logging.Filter):
    """Logging filter that redacts the message, args and ``extra`` fields in place.

    Attach to handlers as defence in depth (Agent 1's JSON formatter also calls ``redact``).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = scrub_text(record.msg)
            if record.args:
                if isinstance(record.args, Mapping):
                    record.args = redact(dict(record.args))
                else:
                    record.args = tuple(redact(list(record.args)))
            for key in list(vars(record)):
                if key in _STD_LOG_ATTRS:
                    continue
                current = getattr(record, key)
                setattr(record, key, REDACTED if is_sensitive_key(key) else redact(current))
        except Exception:  # pragma: no cover - logging must never fail
            record.msg = "[log record redaction failed]"
            record.args = None
        return True
