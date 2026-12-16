"""Redaction unit tests (synthetic values; fake tokens generated inline)."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from app.domain.enums import TranscriptSourceKind
from app.domain.models import EmailMessage, Transcript, TranscriptRef, TranscriptSegment
from app.security.redaction import REDACTED, RedactingFilter, Redactor, redact, scrub_text

FAKE_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0LXVzZXIifQ.c2lnbmF0dXJlLXZhbHVl"
FAKE_ACCESS = "ya29.a0AfB_byC-synthetic-access-token-value"
FAKE_REFRESH = "1//0gSyntheticRefreshTokenValue-abcdefgh"
FAKE_OPENAI = "sk-proj-SYNTHETICabcdefghijklmnop1234"
FAKE_ANTHROPIC = "sk-ant-api03-SYNTHETICabcdefghijklmnop"
FAKE_GOOGLE_KEY = "AIza" + "S" * 35


@pytest.mark.parametrize(
    "key",
    ["token", "access_token", "refresh_token", "Authorization", "X-Goog-Channel-Token",
     "client_secret", "password", "api_key", "apiKey", "cookie", "Set-Cookie", "content",
     "transcript", "transcript_text", "text", "body", "html", "html_body", "prompt",
     "system_prompt", "summary", "executive_summary", "openai_api_key", "db_password",
     "next_sync_token", "x-goog-iap-jwt-assertion", "private_key"],
)
def test_sensitive_keys_redacted(key: str) -> None:
    out = redact({key: "some value", "nested": [{key: {"deep": 1}}]})
    assert out[key] == REDACTED
    assert out["nested"][0][key] == REDACTED


@pytest.mark.parametrize("key", ["input_tokens", "output_tokens", "status", "meeting_id",
                                 "error_type", "code", "action"])
def test_non_sensitive_keys_kept(key: str) -> None:
    assert redact({key: 42}) == {key: 42}


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"Authorization: Bearer {FAKE_ACCESS}", FAKE_ACCESS),
        ("bearer abc.def-ghi", "abc.def-ghi"),
        (f"token is {FAKE_JWT} ok", FAKE_JWT),
        (f"got {FAKE_ACCESS}", FAKE_ACCESS),
        (f"refresh={FAKE_REFRESH}", FAKE_REFRESH),
        (f"key {FAKE_OPENAI}", FAKE_OPENAI),
        (f"key {FAKE_ANTHROPIC}", FAKE_ANTHROPIC),
        (f"key {FAKE_GOOGLE_KEY}", FAKE_GOOGLE_KEY),
        ('{"access_token": "abc123secret", "x": 1}', "abc123secret"),
        ("https://x.test/cb?code=4/0AbcSynthetic&state=1", "4/0AbcSynthetic"),
        ("GET /api?access_token=zzzSynthetic", "zzzSynthetic"),
        ("-----BEGIN PRIVATE KEY-----\nMIIEsynthetic\n-----END PRIVATE KEY-----", "MIIEsynthetic"),
        ("client secret GOCSPX-SyntheticSecret123", "GOCSPX-SyntheticSecret123"),
    ],
)
def test_credential_patterns_scrubbed(text: str, secret: str) -> None:
    out = scrub_text(text)
    assert secret not in out


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("SSN 123-45-6789 on file", "123-45-6789"),
        ("ssn: 123456789", "123456789"),
        ("call (555) 123-4567", "123-4567"),
        ("call 555-123-4567", "555-123-4567"),
        ("call +1 555 123 4567", "555 123 4567"),
        ("DOB: 01/02/1980", "01/02/1980"),
        ("date of birth March 3, 1975", "March 3, 1975"),
        ("MRN: AB123456", "AB123456"),
        ("medical record number 99887766", "99887766"),
        ("patient id: P-000123", "P-000123"),
    ],
)
def test_phi_like_patterns_scrubbed(text: str, secret: str) -> None:
    assert secret not in scrub_text(text)


def test_email_partially_masked() -> None:
    out = scrub_text("sent to alex.rivera@orcarehab.com and pat@example.com")
    assert "alex.rivera@" not in out
    assert "a***@orcarehab.com" in out
    assert "p***@example.com" in out
    assert scrub_text("x alex.rivera@orcarehab.com", mask_emails=False).endswith(
        "alex.rivera@orcarehab.com")


@pytest.mark.parametrize(
    "benign",
    ["3f2b1c9e-1234-4abc-9def-0123456789ab", "2026-12-16T10:00:00+00:00",
     "spaces/AAAAxyz", "conferenceRecords/abc-123/transcripts/def", "job attempt 3 of 6",
     "calendar-sync:push:chan-1:42"],
)
def test_benign_identifiers_unchanged(benign: str) -> None:
    assert scrub_text(benign) == benign


def test_transcript_like_log_record() -> None:
    record = {
        "event": "analysis complete",
        "meeting_instance_id": str(uuid.uuid4()),
        "transcript": "[T0001] Jordan: patient John has MRN 12345678",
        "segments": [{"text": "confidential clinical detail"}],
        "prompt": "SYSTEM: summarize ...",
        "usage": {"input_tokens": 1200, "output_tokens": 300},
        "headers": {"authorization": f"Bearer {FAKE_JWT}", "x-request-id": "abc"},
    }
    out = redact(record)
    blob = json.dumps(out)
    for leaked in ("John", "MRN 12345678", "clinical detail", "SYSTEM:", FAKE_JWT):
        assert leaked not in blob
    assert out["usage"] == {"input_tokens": 1200, "output_tokens": 300}
    assert out["headers"]["x-request-id"] == "abc"


def test_pydantic_models_and_domain_objects() -> None:
    transcript = Transcript(
        ref=TranscriptRef(source=TranscriptSourceKind.MOCK),
        segments=(TranscriptSegment(ref="T0001", speaker="Sam", text="secret plan"),),
    )
    assert "secret plan" not in json.dumps(redact(transcript), default=str)
    email = EmailMessage(to=("alex.rivera@orcarehab.com",), subject="Recap",
                         html_body="<p>PHI here</p>", text_body="PHI here",
                         idempotency_key="k")
    out = redact(email)
    assert out["html_body"] == REDACTED
    assert out["text_body"] == REDACTED


def test_any_type_never_raises() -> None:
    class Color(Enum):
        RED = "red"

    @dataclasses.dataclass
    class DC:
        password: str
        n: int

    class Weird:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    class M(BaseModel):
        api_key: str
        note: str

    deep: list[Any] = [1]
    for _ in range(60):
        deep = [deep]
    cyclic: dict[str, Any] = {"a": 1}
    cyclic["self"] = cyclic
    values: list[Any] = [
        None, 1, 1.5, True, b"\x00\x01", bytearray(b"ab"), Color.RED, datetime.now(UTC),
        uuid.uuid4(), SecretStr("s3cr3t"), DC(password="p", n=1), Weird(), cyclic,
        M(api_key="k", note="call 555-123-4567"), {1, 2}, frozenset({"a"}),
        ValueError(f"bad token {FAKE_JWT}"), object(), deep,
        {("tuple", "key"): "v"},
    ]
    for v in values:
        redact(v)  # must not raise
    assert redact(SecretStr("s3cr3t")) == REDACTED
    assert redact(DC(password="p", n=1)) == {"password": REDACTED, "n": 1}
    assert redact(cyclic)["self"] == "[CYCLE]"
    assert FAKE_JWT not in redact(ValueError(f"bad token {FAKE_JWT}"))
    assert redact(b"\x00\x01") == "[BYTES len=2]"
    assert redact(M(api_key="k", note="call 555-123-4567")) == {
        "api_key": REDACTED, "note": "call [REDACTED_PHONE]"}


def test_input_not_mutated() -> None:
    original = {"token": "abc", "list": [{"password": "x"}]}
    redact(original)
    assert original == {"token": "abc", "list": [{"password": "x"}]}


def test_redactor_port() -> None:
    assert Redactor().redact({"token": "x"}) == {"token": REDACTED}
    assert Redactor(mask_emails=False).redact("a@orcarehab.com") == "a@orcarehab.com"


def test_redacting_filter_on_log_records() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    handler.setFormatter(logging.Formatter("%(message)s %(transcript)s %(meta)s"))
    log = logging.getLogger("orca.test.redaction")
    log.addHandler(handler)
    log.propagate = False
    try:
        log.warning("auth header Bearer %s for %s", FAKE_ACCESS, "jordan.lee@orcarehab.com",
                    extra={"transcript": "Patient discussion", "meta": {"api_key": "k1"}})
    finally:
        log.removeHandler(handler)
    out = stream.getvalue()
    assert FAKE_ACCESS not in out
    assert "Patient discussion" not in out
    assert "k1" not in out
    assert "jordan.lee@" not in out


def test_exception_data_scrubbed() -> None:
    from pydantic import BaseModel, ValidationError

    class Out(BaseModel):
        n: int

    try:
        Out(n="Patient Jane reported chest pain")  # type: ignore[arg-type]
    except ValidationError as exc:
        text = scrub_text(str(exc))
    assert "chest pain" not in text
    assert "input_value=[REDACTED]" in text
    sa = ("(sqlalchemy.exc.DataError) value too long\n[SQL: INSERT INTO t (content) "
          "VALUES ($1)]\n[parameters: ('Jordan said the diagnosis is X',)]\n"
          "(Background on this error at: https://sqlalche.me/e/20/9h9h)")
    out = scrub_text(sa)
    assert "diagnosis" not in out
    assert "[SQL: INSERT" in out
