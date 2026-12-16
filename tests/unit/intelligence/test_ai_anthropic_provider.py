"""Anthropic provider against the real anthropic SDK with an in-process HTTP transport.

anthropic-python 2.x uses ``httpx2`` internally (respx does not intercept it), so an
``httpx2.MockTransport`` client is injected; the conftest blocks all network access.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from ai_test_helpers import FakeSecrets, MockHTTP, analysis_dict, no_sleep

from app.core.exceptions import AIOutputValidationError, AIProviderError
from app.domain.ports import AIRequest
from app.intelligence.providers.anthropic import TOOL_NAME, AnthropicProvider
from app.intelligence.schemas import MeetingAnalysisOutput


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)


def msg(content: list[dict[str, Any]], stop_reason: str = "end_turn"
        ) -> tuple[int, dict[str, Any], None]:
    return 200, {
        "id": "msg_test", "type": "message", "role": "assistant", "model": "example-claude",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 900, "output_tokens": 250,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 100},
    }, None


def err(status: int, kind: str) -> tuple[int, dict[str, Any], None]:
    return status, {"type": "error", "error": {"type": kind, "message": "x"}}, None


def provider(http: MockHTTP, **kw: Any) -> AnthropicProvider:
    secrets = FakeSecrets()

    async def load() -> str:
        return await secrets.get_secret("anthropic-secret")

    return AnthropicProvider(model="example-claude", api_key_loader=load, timeout_seconds=5,
                             max_retries=2, sleep=no_sleep, http_client=http.client(), **kw)


REQ = AIRequest(system_prompt="SYSTEM", user_content="USER DATA", max_output_tokens=3000)
TEXT_OK = msg([{"type": "text", "text": json.dumps(analysis_dict())}])


async def test_json_schema_mode_request_and_parse() -> None:
    http = MockHTTP(TEXT_OK)
    resp = await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert resp.parsed.action_items[0].assignee_name == "Priya Shah"
    assert resp.usage.input_tokens == 1000  # includes cache read tokens
    assert resp.usage.output_tokens == 250
    req = http.requests[0]
    assert str(req.url) == "https://api.anthropic.com/v1/messages"
    assert req.headers["authorization"] == "Bearer test-api-key-not-real"
    body = http.json()
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert body["system"] == "SYSTEM"
    assert body["messages"] == [{"role": "user", "content": "USER DATA"}]
    assert body["max_tokens"] == 3000
    assert "tools" not in body
    assert "temperature" not in body


async def test_forced_tool_mode_never_executes_tool() -> None:
    http = MockHTTP(msg(
        [{"type": "tool_use", "id": "toolu_1", "name": TOOL_NAME, "input": analysis_dict()}],
        stop_reason="tool_use"))
    resp = await provider(http, structured_mode="tool").generate_structured(
        REQ, MeetingAnalysisOutput)
    assert resp.parsed.decisions
    body = http.json()
    assert len(body["tools"]) == 1
    assert body["tools"][0]["name"] == TOOL_NAME
    assert body["tools"][0]["input_schema"]["type"] == "object"
    assert body["tool_choice"] == {"type": "tool", "name": TOOL_NAME}
    assert "output_config" not in body
    assert http.count == 1  # no tool_result round-trip: the tool is never executed


async def test_tool_mode_missing_tool_block() -> None:
    http = MockHTTP(msg([{"type": "text", "text": "hello"}]))
    with pytest.raises(AIOutputValidationError):
        await provider(http, structured_mode="tool").generate_structured(
            REQ, MeetingAnalysisOutput)


async def test_overloaded_retried() -> None:
    http = MockHTTP(err(529, "overloaded_error"), TEXT_OK)
    await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert http.count == 2


async def test_auth_error_not_retried() -> None:
    http = MockHTTP(err(401, "authentication_error"))
    with pytest.raises(AIProviderError) as ei:
        await provider(http).generate_structured(REQ, MeetingAnalysisOutput)
    assert not ei.value.retryable
    assert http.count == 1


async def test_refusal_and_max_tokens() -> None:
    http = MockHTTP(
        msg([{"type": "text", "text": "no"}], "refusal"),
        msg([{"type": "text", "text": '{"a":'}], "max_tokens"),
    )
    p = provider(http)
    with pytest.raises(AIProviderError) as ei:
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    assert not isinstance(ei.value, AIOutputValidationError)
    with pytest.raises(AIOutputValidationError, match="max_tokens"):
        await p.generate_structured(REQ, MeetingAnalysisOutput)
