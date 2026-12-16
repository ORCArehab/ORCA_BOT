"""OpenAI provider against the real openai SDK with an in-process HTTP transport.

Note: openai-python 3.x uses ``httpx2`` internally, which respx does not intercept; we inject an
``httpx2.MockTransport`` client instead (and the conftest blocks all DNS/network access).
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from ai_test_helpers import FakeSecrets, MockHTTP, analysis_dict, no_sleep

from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout
from app.domain.ports import AIRequest
from app.intelligence.providers.base import usage_of
from app.intelligence.providers.openai import OpenAIProvider
from app.intelligence.schemas import MeetingAnalysisOutput

SECRET = "projects/p/secrets/openai/versions/latest"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def ok(text: str, *, status: str = "completed", refusal: bool = False,
       incomplete_reason: str | None = None) -> tuple[int, dict[str, Any], None]:
    content: list[dict[str, Any]] = (
        [{"type": "refusal", "refusal": "I can't help with that."}] if refusal
        else [{"type": "output_text", "text": text, "annotations": []}]
    )
    return 200, {
        "id": "resp_test", "object": "response", "created_at": 1700000000, "status": status,
        "model": "example-model-2027", "output": [{
            "type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
            "content": content,
        }],
        "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
        "parallel_tool_calls": False, "tool_choice": "none", "tools": [],
        "usage": {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500,
                  "input_tokens_details": {"cached_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 0}},
    }, None


def provider(http: MockHTTP, secrets: FakeSecrets | None = None, **kw: Any) -> OpenAIProvider:
    s = secrets or FakeSecrets()

    async def load() -> str:
        return await s.get_secret(SECRET)

    return OpenAIProvider(model="example-model", api_key_loader=load, timeout_seconds=5,
                          max_retries=2, sleep=no_sleep, http_client=http.client(), **kw)


REQ = AIRequest(system_prompt="SYSTEM", user_content="USER DATA", max_output_tokens=2000)
GOOD = json.dumps(analysis_dict())


async def test_structured_request_shape_and_usage() -> None:
    secrets = FakeSecrets()
    http = MockHTTP(ok(GOOD))
    resp = await provider(http, secrets).generate_structured(REQ, MeetingAnalysisOutput)

    assert resp.parsed.decisions[0].certainty == "EXPLICIT"
    assert resp.usage.input_tokens == 1200
    assert resp.usage.output_tokens == 300
    assert resp.model == "example-model-2027"
    assert secrets.requested == [SECRET]
    req = http.requests[0]
    assert str(req.url) == "https://api.openai.com/v1/responses"
    assert req.headers["authorization"] == "Bearer test-api-key-not-real"
    body = http.json()
    fmt = body["text"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["strict"] is True
    assert fmt["name"] == "MeetingAnalysisOutput"
    assert fmt["schema"]["additionalProperties"] is False
    assert body["instructions"] == "SYSTEM"
    assert body["input"] == [{"role": "user", "content": "USER DATA"}]
    assert body["store"] is False
    assert body["max_output_tokens"] == 2000
    assert "tools" not in body
    assert "temperature" not in body


async def test_temperature_sent_only_when_enabled() -> None:
    http = MockHTTP(ok(GOOD))
    await provider(http, send_temperature=True).generate_structured(REQ, MeetingAnalysisOutput)
    assert http.json()["temperature"] == pytest.approx(0.1)


async def test_rate_limit_and_5xx_then_success() -> None:
    http = MockHTTP(
        (429, {"error": {"message": "rate", "type": "rate_limit"}}, {"retry-after": "0"}),
        (500, {"error": {"message": "x"}}, None),
        ok(GOOD),
    )
    resp = await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert resp.parsed.executive_summary
    assert http.count == 3


async def test_bad_request_not_retried() -> None:
    http = MockHTTP((400, {"error": {"message": "bad schema"}}, None))
    with pytest.raises(AIProviderError) as ei:
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert not ei.value.retryable
    assert http.count == 1


async def test_timeout_mapped_and_retried() -> None:
    http = MockHTTP(httpx2.ReadTimeout("slow"))
    with pytest.raises(AITimeout):
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert http.count == 3  # 1 + 2 retries


async def test_malformed_output_raises_validation_error_with_usage() -> None:
    http = MockHTTP(ok("{not json"))
    with pytest.raises(AIOutputValidationError) as ei:
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    usage = usage_of(ei.value)
    assert usage is not None
    assert usage.input_tokens == 1200
    assert http.count == 1  # validation errors are not retried at transport level


async def test_incomplete_output() -> None:
    http = MockHTTP(ok('{"meeting_title": "tru', status="incomplete",
                       incomplete_reason="max_output_tokens"))
    with pytest.raises(AIOutputValidationError, match="max_output_tokens"):
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)


async def test_refusal_is_non_retryable_error() -> None:
    http = MockHTTP(ok("", refusal=True))
    with pytest.raises(AIProviderError) as ei:
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert not isinstance(ei.value, AIOutputValidationError)
    assert not ei.value.retryable


async def test_network_is_blocked_without_injected_transport() -> None:
    """Safety net: with the real SDK transport, the conftest guard blocks DNS, so no request
    can ever reach api.openai.com from unit tests."""
    async def load() -> str:
        return "test-api-key-not-real"

    p = OpenAIProvider(model="m", api_key_loader=load, timeout_seconds=5, max_retries=0,
                       sleep=no_sleep)
    with pytest.raises(AIProviderError) as ei:
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    assert "connection" in ei.value.message.lower()
