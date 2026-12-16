from __future__ import annotations

import json
import logging

from app.core.logging import JsonFormatter, TextFormatter, fallback_redact, resolve_redactor
from app.core.request_context import bind_context, parse_cloud_trace, sanitize_request_id


def _record(msg: str, **extra: object) -> logging.LogRecord:
    rec = logging.LogRecord("orca.test", logging.WARNING, __file__, 10, msg, None, None)
    for k, v in extra.items():
        setattr(rec, k, v)
    return rec


def test_json_formatter_cloud_logging_fields_and_redaction() -> None:
    redact, _is_fallback = resolve_redactor()
    fmt = JsonFormatter(redact=redact, project_id="orca-proj", service_name="orca-ai")
    with bind_context(request_id="rid-1", trace_id="a" * 32, span_id="7", job_id="job-9"):
        line = fmt.format(_record("hello", access_token="ya29.secretvalue1234567890",
                                  transcript="Patient said private things",
                                  meeting_instance_id="m-1"))
    entry = json.loads(line)
    assert entry["severity"] == "WARNING"
    assert entry["message"] == "hello"
    assert entry["request_id"] == "rid-1"
    assert entry["job_id"] == "job-9"
    assert entry["logging.googleapis.com/trace"] == f"projects/orca-proj/traces/{'a' * 32}"
    assert entry["logging.googleapis.com/spanId"] == "7"
    assert "ya29.secretvalue" not in line
    assert "private things" not in line
    assert entry["meeting_instance_id"] == "m-1"


def test_json_formatter_exception_and_bad_args() -> None:
    fmt = JsonFormatter(redact=fallback_redact)
    try:
        raise ValueError("Bearer abc.def.ghi")
    except ValueError:
        import sys

        rec = _record("failed")
        rec.exc_info = sys.exc_info()
    entry = json.loads(fmt.format(rec))
    assert "ValueError" in entry["exception"]
    assert "abc.def.ghi" not in entry["exception"]
    bad = logging.LogRecord("x", logging.INFO, __file__, 1, "%s %s", ("only-one",), None)
    assert json.loads(fmt.format(bad))["message"] == "%s %s"


def test_fallback_redactor() -> None:
    out = fallback_redact({"authorization": "Bearer x", "nested": {"body": "email body"},
                           "note": "contact alex.rivera@orcarehab.com key sk-abcdefghijklmnop",
                           "count": 3})
    assert out["authorization"] == "[REDACTED]"
    assert out["nested"]["body"] == "[REDACTED]"
    assert "alex.rivera" not in out["note"]
    assert "sk-abcdefghijklmnop" not in out["note"]
    assert out["count"] == 3


def test_text_formatter_includes_request_id() -> None:
    fmt = TextFormatter(redact=fallback_redact)
    with bind_context(request_id="rid-x"):
        assert fmt.format(_record("hi", token="t0k")).startswith("[rid-x]")


def test_request_context_helpers() -> None:
    assert parse_cloud_trace("105445aa7843bc8bf206b12000100000/1;o=1") == (
        "105445aa7843bc8bf206b12000100000", "1")
    assert parse_cloud_trace("garbage") == (None, None)
    assert sanitize_request_id("ok-123") == "ok-123"
    assert sanitize_request_id("x" * 65) is None
