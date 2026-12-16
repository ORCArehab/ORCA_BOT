"""Structured logging (Cloud Logging compatible JSON) with request-id correlation.

Every record is passed through ``app.security.redaction.redact`` (Agent 6) before it is
serialized. If that module cannot be imported a conservative local redactor is used and a
warning is logged once. Callers must still never log transcript text, prompts, AI output,
email bodies, tokens or secrets: redaction is defence in depth, not a licence.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from app.core.request_context import get_context

RedactFn = Callable[[Any], Any]

# Attributes present on every LogRecord; everything else came from ``extra=``.
_STANDARD_ATTRS = frozenset(
    {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename", "module",
        "exc_info", "exc_text", "stack_info", "lineno", "funcName", "created", "msecs",
        "relativeCreated", "thread", "threadName", "processName", "process", "taskName",
        "message", "asctime",
    }
)

_SEVERITY = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}

# ---------------------------------------------------------------------------------------------
# Fallback redactor (only used when app.security.redaction is unavailable)
# ---------------------------------------------------------------------------------------------

_FALLBACK_KEY_RE = re.compile(
    r"(token|secret|password|passwd|authorization|auth|cookie|credential|private|api_?key|"
    r"transcript|text|body|html|prompt|content|segments|entries|output|completion|"
    r"analysis|summary|database_url|dsn)",
    re.IGNORECASE,
)
_FALLBACK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [REDACTED]"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*"), "[REDACTED_JWT]"),
    (re.compile(r"ya29\.[A-Za-z0-9_\-]+"), "[REDACTED_TOKEN]"),
    (re.compile(r"1//[A-Za-z0-9_\-]{10,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[REDACTED_KEY]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})"), r"***@\1"),
)


def fallback_redact(value: Any, _depth: int = 0) -> Any:
    """Conservative redactor: drops values under sensitive-looking keys, scrubs strings."""
    if _depth > 20:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            out[key] = "[REDACTED]" if _FALLBACK_KEY_RE.search(key) else fallback_redact(
                v, _depth + 1
            )
        return out
    if isinstance(value, list | tuple | set | frozenset):
        return [fallback_redact(v, _depth + 1) for v in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    text = value if isinstance(value, str) else str(value)
    for pattern, repl in _FALLBACK_PATTERNS:
        text = pattern.sub(repl, text)
    return text[:20_000]


def resolve_redactor() -> tuple[RedactFn, bool]:
    """Returns (redact_fn, is_fallback)."""
    try:
        from app.security.redaction import redact
    except ImportError:  # pragma: no cover - exercised only before A6 is integrated
        return fallback_redact, True
    return redact, False


# ---------------------------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per line, Cloud Logging structured-log fields."""

    def __init__(self, *, redact: RedactFn, project_id: str | None = None,
                 service_name: str | None = None) -> None:
        super().__init__()
        self._redact = redact
        self._project_id = project_id
        self._service = service_name

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:  # bad %-format args must never break logging
            message = str(record.msg)
        payload: dict[str, Any] = {"message": message}
        extras = {k: v for k, v in record.__dict__.items()
                  if k not in _STANDARD_ATTRS and not k.startswith("_")}
        if extras:
            payload.update(extras)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exception"] = record.exc_text
        try:
            redacted = self._redact(payload)
        except Exception:
            redacted = fallback_redact(payload)
        if not isinstance(redacted, dict):
            redacted = {"message": str(redacted)}

        entry: dict[str, Any] = {
            "severity": _SEVERITY.get(record.levelno, record.levelname),
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "logger": record.name,
        }
        if self._service:
            entry["service"] = self._service
        ctx = get_context()
        if ctx is not None:
            entry["request_id"] = ctx.request_id
            if ctx.job_id:
                entry["job_id"] = ctx.job_id
            if ctx.trace_id and self._project_id:
                entry["logging.googleapis.com/trace"] = (
                    f"projects/{self._project_id}/traces/{ctx.trace_id}"
                )
                if ctx.span_id:
                    entry["logging.googleapis.com/spanId"] = ctx.span_id
        entry["logging.googleapis.com/sourceLocation"] = {
            "file": record.pathname, "line": record.lineno, "function": record.funcName,
        }
        entry.update(redacted)
        return json.dumps(entry, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    """Human-readable local format; still redacts message and extras."""

    def __init__(self, *, redact: RedactFn) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = {k: v for k, v in record.__dict__.items()
                  if k not in _STANDARD_ATTRS and not k.startswith("_")}
        ctx = get_context()
        prefix = f"[{ctx.request_id}] " if ctx else ""
        try:
            line = self._redact(base)
            extra_out = self._redact(extras) if extras else None
        except Exception:
            line, extra_out = fallback_redact(base), fallback_redact(extras)
        return f"{prefix}{line}" + (f" {extra_out}" if extra_out else "")


def configure_logging(*, level: str = "INFO", json_output: bool = True,
                      project_id: str | None = None, service_name: str | None = None) -> None:
    """Idempotently install a single stdout handler on the root logger."""
    redact, is_fallback = resolve_redactor()
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name("orca-root")
    formatter: logging.Formatter = (
        JsonFormatter(redact=redact, project_id=project_id, service_name=service_name)
        if json_output else TextFormatter(redact=redact)
    )
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for existing in list(root.handlers):
        if existing.get_name() == "orca-root":
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Quiet noisy libraries; never log HTTP bodies.
    for noisy in ("httpx", "httpcore", "google.auth", "urllib3", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if is_fallback:
        logging.getLogger(__name__).warning(
            "app.security.redaction unavailable; using conservative fallback redactor"
        )
