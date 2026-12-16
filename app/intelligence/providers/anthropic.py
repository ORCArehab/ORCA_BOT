"""Anthropic (Claude) provider — Messages API with structured output.

Two structured-output strategies (verified against anthropic-python 2.x and the Claude
"Structured outputs" docs, Dec 2026):

* ``"output_config"`` (default): ``output_config={"format": {"type": "json_schema", "schema": …}}``
  — the GA structured-outputs feature; Claude returns JSON text matching the schema.
* ``"tool"``: a single forced tool (``tool_choice={"type": "tool", "name": …}``) whose
  ``input_schema`` is the target schema, with ``strict: true``. The tool is NEVER executed — its
  ``input`` is only validated as the structured result. Use for endpoints/models without
  ``output_config`` support.

``temperature`` is omitted by default (newer Claude models reject non-default sampling
parameters); enable with ``send_temperature=True`` only for models that accept it.
``stop_reason == "refusal"`` -> non-retryable ``AIProviderError``; ``"max_tokens"`` ->
``AIOutputValidationError``. SDK retries are disabled; retries are bounded here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal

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

KeyLoader = Callable[[], Awaitable[str]]
StructuredMode = Literal["output_config", "tool"]
STRUCTURED_MODES: tuple[StructuredMode, ...] = ("output_config", "tool")
TOOL_NAME = "record_structured_output"


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        api_key_loader: KeyLoader,
        timeout_seconds: float,
        max_retries: int,
        structured_mode: StructuredMode = "output_config",
        temperature: float = 0.1,
        send_temperature: bool = False,
        client: Any | None = None,
        http_client: Any | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.model = model
        self._api_key_loader = api_key_loader
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        if structured_mode not in STRUCTURED_MODES:
            raise ConfigurationError(f"unsupported anthropic structured mode: {structured_mode}")
        self._mode = structured_mode
        self._temperature = temperature
        self._send_temperature = send_temperature
        self._client = client
        self._http_client = http_client  # optional SDK transport client (tests / proxies)
        self._sleep = sleep

    def count_tokens(self, text: str) -> int:
        return approx_token_count(text)

    async def _get_client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on environment
                raise ConfigurationError(
                    "anthropic package not installed (pip install 'orca-ai[anthropic]')"
                ) from exc
            api_key = await self._api_key_loader()
            self._client = anthropic.AsyncAnthropic(
                api_key=api_key, timeout=self._timeout, max_retries=0,
                http_client=self._http_client,
            )
        return self._client

    def _build_kwargs(self, request: AIRequest, schema: type[BaseModel]) -> dict[str, Any]:
        json_schema = strict_json_schema(schema)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": request.max_output_tokens,
            "system": request.system_prompt,
            "messages": [{"role": "user", "content": request.user_content}],
        }
        if self._mode == "tool":
            kwargs["tools"] = [{
                "name": TOOL_NAME,
                "description": "Record the structured meeting analysis. This tool has no "
                               "side effects; it only captures the JSON result.",
                "input_schema": json_schema,
                "strict": True,
            }]
            kwargs["tool_choice"] = {"type": "tool", "name": TOOL_NAME}
        else:
            kwargs["output_config"] = {"format": {"type": "json_schema", "schema": json_schema}}
        if self._send_temperature:
            kwargs["temperature"] = request.temperature
        return kwargs

    async def generate_structured[S: BaseModel](
        self, request: AIRequest, schema: type[S]
    ) -> AIResponse[S]:
        client = await self._get_client()
        kwargs = self._build_kwargs(request, schema)

        async def _call() -> Any:
            return await client.messages.create(**kwargs)

        message = await call_with_retries(
            _call, provider=self.name, timeout_seconds=self._timeout,
            max_retries=self._max_retries, sleep=self._sleep,
        )
        u = getattr(message, "usage", None)
        usage = TokenUsage(
            input_tokens=safe_int(getattr(u, "input_tokens", 0))
            + safe_int(getattr(u, "cache_creation_input_tokens", 0))
            + safe_int(getattr(u, "cache_read_input_tokens", 0)),
            output_tokens=safe_int(getattr(u, "output_tokens", 0)),
        )
        stop_reason = getattr(message, "stop_reason", None)
        try:
            parsed = self._extract(message, stop_reason, schema)
        except AIOutputValidationError as exc:
            attach_usage(exc, usage)
            raise
        return AIResponse(
            parsed=parsed,
            usage=usage,
            model=str(getattr(message, "model", None) or self.model),
            raw_finish_reason=stop_reason,
        )

    def _extract[S: BaseModel](self, message: Any, stop_reason: Any, schema: type[S]) -> S:
        if stop_reason == "refusal":
            err = AIProviderError("anthropic: model refused the request")
            err.retryable = False
            raise err
        if stop_reason == "max_tokens":
            raise AIOutputValidationError("anthropic: output truncated (max_tokens)")
        blocks = getattr(message, "content", None) or []
        if self._mode == "tool":
            for block in blocks:
                if getattr(block, "type", None) == "tool_use" and (
                    getattr(block, "name", None) == TOOL_NAME
                ):
                    tool_input = getattr(block, "input", None)
                    return parse_structured(
                        tool_input if isinstance(tool_input, dict) else None, schema
                    )
            raise AIOutputValidationError("anthropic: forced tool output missing")
        text = "".join(
            str(getattr(b, "text", "")) for b in blocks if getattr(b, "type", None) == "text"
        )
        return parse_structured(text, schema)
