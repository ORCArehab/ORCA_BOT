"""Vertex AI Gemini provider via the ``google-genai`` SDK.

* ``genai.Client(vertexai=True, project=settings.gcp_project_id,
  location=settings.vertex_location)`` — authentication is Application Default Credentials
  (Cloud Run service account; ``gcloud auth application-default login`` locally). No API key.
  (google-genai 3.x also exposes ``enterprise=True``; ``vertexai=True`` remains supported.)
* Structured output: ``GenerateContentConfig(response_mime_type="application/json",
  response_json_schema=<schema>)`` — nullable fields expressed with ``anyOf`` for maximum
  compatibility with the Gemini JSON-schema subset.
* No ``tools``; automatic function calling is explicitly disabled.
* ``finish_reason`` MAX_TOKENS -> ``AIOutputValidationError``; SAFETY/PROHIBITED/BLOCKLIST or a
  blocked prompt -> non-retryable ``AIProviderError``. SDK retries are left at their default
  (none) and bounded here.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from app.core.exceptions import AIOutputValidationError, AIProviderError, ConfigurationError
from app.domain.models import TokenUsage
from app.domain.ports import AIRequest, AIResponse
from app.intelligence.providers.base import (
    Sleep,
    attach_usage,
    call_with_retries,
    parse_structured,
    safe_int,
)
from app.intelligence.schemas.json_schema import strict_json_schema
from app.intelligence.tokens import approx_token_count

_BLOCKED = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"})


def _enum_name(value: Any) -> str | None:
    if value is None:
        return None
    name = getattr(value, "name", None)
    return str(name if name is not None else value)


class VertexGeminiProvider:
    name = "vertex_gemini"

    def __init__(
        self,
        *,
        model: str,
        project: str,
        location: str,
        timeout_seconds: float,
        max_retries: int,
        temperature: float = 0.1,
        send_temperature: bool = True,
        client: Any | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.model = model
        self._project = project
        self._location = location
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._temperature = temperature
        self._send_temperature = send_temperature
        self._client = client
        self._sleep = sleep

    def count_tokens(self, text: str) -> int:
        return approx_token_count(text)

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from google import genai
                from google.genai import types
            except ImportError as exc:  # pragma: no cover - depends on environment
                raise ConfigurationError(
                    "google-genai package not installed (pip install 'orca-ai[vertex]')"
                ) from exc
            self._client = genai.Client(
                vertexai=True,
                project=self._project,
                location=self._location,
                http_options=types.HttpOptions(timeout=int(self._timeout * 1000)),
            )
        return self._client

    def _build_config(self, request: AIRequest, schema: type[BaseModel]) -> Any:
        try:
            from google.genai import types
        except ImportError as exc:  # pragma: no cover
            raise ConfigurationError("google-genai package not installed") from exc
        params: dict[str, Any] = {
            "system_instruction": request.system_prompt,
            "max_output_tokens": request.max_output_tokens,
            "response_mime_type": "application/json",
            "response_json_schema": strict_json_schema(schema, nullable_style="any_of"),
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
            "candidate_count": 1,
        }
        if self._send_temperature:
            params["temperature"] = request.temperature
        return types.GenerateContentConfig(**params)

    async def generate_structured[S: BaseModel](
        self, request: AIRequest, schema: type[S]
    ) -> AIResponse[S]:
        client = self._get_client()
        config = self._build_config(request, schema)

        async def _call() -> Any:
            return await client.aio.models.generate_content(
                model=self.model, contents=request.user_content, config=config
            )

        response = await call_with_retries(
            _call, provider=self.name, timeout_seconds=self._timeout,
            max_retries=self._max_retries, sleep=self._sleep,
        )
        meta = getattr(response, "usage_metadata", None)
        usage = TokenUsage(
            input_tokens=safe_int(getattr(meta, "prompt_token_count", 0)),
            output_tokens=safe_int(getattr(meta, "candidates_token_count", 0))
            + safe_int(getattr(meta, "thoughts_token_count", 0)),
        )
        candidates = getattr(response, "candidates", None) or []
        finish = _enum_name(getattr(candidates[0], "finish_reason", None)) if candidates else None
        try:
            parsed = self._extract(response, finish, schema)
        except AIOutputValidationError as exc:
            attach_usage(exc, usage)
            raise
        return AIResponse(
            parsed=parsed,
            usage=usage,
            model=str(getattr(response, "model_version", None) or self.model),
            raw_finish_reason=finish,
        )

    @staticmethod
    def _extract[S: BaseModel](response: Any, finish: str | None, schema: type[S]) -> S:
        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None) is not None:
            err = AIProviderError("vertex_gemini: prompt blocked")
            err.retryable = False
            raise err
        if finish in _BLOCKED:
            err = AIProviderError(f"vertex_gemini: response blocked ({finish})")
            err.retryable = False
            raise err
        if finish == "MAX_TOKENS":
            raise AIOutputValidationError("vertex_gemini: output truncated (MAX_TOKENS)")
        try:
            text = response.text
        except Exception:
            text = None
        return parse_structured(text, schema)
