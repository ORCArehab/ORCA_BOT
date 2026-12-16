"""Vertex AI Gemini provider with a fake google-genai client (real SDK response types)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from ai_test_helpers import analysis_dict, no_sleep
from google.genai import errors, types

from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout
from app.domain.ports import AIRequest
from app.intelligence.providers.vertex_gemini import VertexGeminiProvider
from app.intelligence.schemas import MeetingAnalysisOutput

REQ = AIRequest(system_prompt="SYSTEM", user_content="USER DATA", max_output_tokens=1500)


def gemini_response(text: str, finish: types.FinishReason = types.FinishReason.STOP
                    ) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            finish_reason=finish,
        )],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=700, candidates_token_count=200, thoughts_token_count=50),
        model_version="example-gemini-001",
    )


class FakeModels:
    def __init__(self, *items: Any) -> None:
        self.items = list(items)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClient:
    def __init__(self, models: FakeModels) -> None:
        self.aio = type("Aio", (), {"models": models})()


def provider(models: FakeModels) -> VertexGeminiProvider:
    return VertexGeminiProvider(model="example-gemini", project="orca-ai-test",
                                location="us-central1", timeout_seconds=5, max_retries=2,
                                client=FakeClient(models), sleep=no_sleep)


async def test_request_config_and_usage() -> None:
    models = FakeModels(gemini_response(json.dumps(analysis_dict())))
    resp = await provider(models).generate_structured(REQ, MeetingAnalysisOutput)
    assert resp.parsed.decisions
    assert resp.usage.input_tokens == 700
    assert resp.usage.output_tokens == 250
    assert resp.model == "example-gemini-001"
    call = models.calls[0]
    assert call["model"] == "example-gemini"
    assert call["contents"] == "USER DATA"
    cfg: types.GenerateContentConfig = call["config"]
    assert cfg.system_instruction == "SYSTEM"
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_json_schema["additionalProperties"] is False
    assert cfg.response_schema is None
    assert not cfg.tools
    assert cfg.automatic_function_calling is not None
    assert cfg.automatic_function_calling.disable is True
    assert cfg.max_output_tokens == 1500


async def test_server_error_retried_then_success() -> None:
    models = FakeModels(
        errors.ServerError(503, {"error": {"code": 503, "message": "x",
                                           "status": "UNAVAILABLE"}}),
        gemini_response(json.dumps(analysis_dict())),
    )
    await provider(models).generate_structured(REQ, MeetingAnalysisOutput)
    assert len(models.calls) == 2


async def test_client_error_not_retried() -> None:
    models = FakeModels(errors.ClientError(403, {"error": {"code": 403, "message": "denied",
                                                           "status": "PERMISSION_DENIED"}}))
    with pytest.raises(AIProviderError) as ei:
        await provider(models).generate_structured(REQ, MeetingAnalysisOutput)
    assert not ei.value.retryable
    assert len(models.calls) == 1


async def test_timeout() -> None:
    models = FakeModels(TimeoutError())
    with pytest.raises(AITimeout):
        await provider(models).generate_structured(REQ, MeetingAnalysisOutput)
    assert len(models.calls) == 3


async def test_max_tokens_and_safety() -> None:
    p = provider(FakeModels(gemini_response('{"a', types.FinishReason.MAX_TOKENS)))
    with pytest.raises(AIOutputValidationError):
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    p = provider(FakeModels(gemini_response("", types.FinishReason.SAFETY)))
    with pytest.raises(AIProviderError) as ei:
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    assert not ei.value.retryable


async def test_malformed_json() -> None:
    p = provider(FakeModels(gemini_response("not json at all")))
    with pytest.raises(AIOutputValidationError):
        await p.generate_structured(REQ, MeetingAnalysisOutput)


def test_client_uses_vertex_adc(monkeypatch: pytest.MonkeyPatch) -> None:
    created: dict[str, Any] = {}

    class RecordingClient:
        def __init__(self, **kwargs: Any) -> None:
            created.update(kwargs)

    from google import genai

    monkeypatch.setattr(genai, "Client", RecordingClient)
    p = VertexGeminiProvider(model="m", project="orca-ai-test", location="us-east4",
                             timeout_seconds=30, max_retries=0)
    p._get_client()
    assert created["vertexai"] is True
    assert created["project"] == "orca-ai-test"
    assert created["location"] == "us-east4"
    assert "api_key" not in created  # ADC only
    assert created["http_options"].timeout == 30_000
