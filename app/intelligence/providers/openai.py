"""OpenAI provider — Responses API with Structured Outputs (``text.format`` json_schema, strict).

Request shape (verified against openai-python 3.x and the Structured Outputs guide):

    client.responses.create(
        model=..., instructions=<system>, input=[{"role": "user", "content": <user>}],
        text={"format": {"type": "json_schema", "name": ..., "schema": ..., "strict": True}},
        max_output_tokens=..., store=False,
    )

* ``store=False``: do not persist the response at OpenAI (data minimization; ZDR/BAA must
  still be arranged contractually — see docs/AI_PROVIDERS.md).
* No ``tools`` are ever sent.
* ``temperature`` is omitted by default because current reasoning models reject it; enable with
  ``send_temperature=True`` for models that accept it.
* Refusals (``refusal`` content part) -> non-retryable ``AIProviderError``; ``status ==
  "incomplete"`` (e.g. max_output_tokens) -> ``AIOutputValidationError``.
* SDK-level retries are disabled (``max_retries=0``); retries are bounded here.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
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

KeyLoader = Callable[[], Awaitable[str]]


def _schema_name(schema: type[BaseModel]) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", schema.__name__)[:64]


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        api_key_loader: KeyLoader,
        timeout_seconds: float,
        max_retries: int,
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
                import openai
            except ImportError as exc:  # pragma: no cover - depends on environment
                raise ConfigurationError(
                    "openai package not installed (pip install 'orca-ai[openai]')"
                ) from exc
            api_key = await self._api_key_loader()
            self._client = openai.AsyncOpenAI(
                api_key=api_key, timeout=self._timeout, max_retries=0,
                http_client=self._http_client,
            )
        return self._client

    async def generate_structured[S: BaseModel](
        self, request: AIRequest, schema: type[S]
    ) -> AIResponse[S]:
        client = await self._get_client()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "instructions": request.system_prompt,
            "input": [{"role": "user", "content": request.user_content}],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": _schema_name(schema),
                    "schema": strict_json_schema(schema),
                    "strict": True,
                }
            },
            "max_output_tokens": request.max_output_tokens,
            "store": False,
        }
        if self._send_temperature:
            kwargs["temperature"] = request.temperature

        async def _call() -> Any:
            return await client.responses.create(**kwargs)

        response = await call_with_retries(
            _call, provider=self.name, timeout_seconds=self._timeout,
            max_retries=self._max_retries, sleep=self._sleep,
        )
        usage = TokenUsage(
            input_tokens=safe_int(getattr(response.usage, "input_tokens", 0)),
            output_tokens=safe_int(getattr(response.usage, "output_tokens", 0)),
        )
        status = getattr(response, "status", None)
        try:
            parsed = self._extract(response, status, schema)
        except AIOutputValidationError as exc:
            attach_usage(exc, usage)
            raise
        return AIResponse(
            parsed=parsed,
            usage=usage,
            model=str(getattr(response, "model", None) or self.model),
            raw_finish_reason=status,
        )

    @staticmethod
    def _extract[S: BaseModel](response: Any, status: Any, schema: type[S]) -> S:
        for item in getattr(response, "output", None) or []:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    err = AIProviderError("openai: model refused the request")
                    err.retryable = False
                    raise err
        if status == "incomplete":
            details = getattr(response, "incomplete_details", None)
            reason = getattr(details, "reason", None) or "unknown"
            raise AIOutputValidationError(f"openai: incomplete output ({reason})")
        return parse_structured(response.output_text, schema)
