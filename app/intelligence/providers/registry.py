"""Provider registry: builds the configured provider(s) and enforces approval rules.

Rules (deterministic, enforced at build time):

1. ``mock`` is always allowed.
2. Any other provider must be in ``settings.ai_provider_allowlist`` -> else ``ProviderNotAllowed``.
3. Non-mock providers are refused when ``capabilities_for(mode).use_real_ai`` is False
   (MOCK / READ_ONLY) -> ``ProviderNotAllowed``.
4. When the mode does not allow AI at all (``run_ai`` False, e.g. READ_ONLY) a
   :class:`DisabledAIProvider` is returned that raises ``ModeViolation`` on use, so the service
   can still boot.
5. A fallback provider is built ONLY if ``settings.ai_fallback_provider`` is set AND passes the
   same checks. There is never an implicit fallback.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from app.core.config import Settings
from app.core.exceptions import ConfigurationError, ModeViolation, ProviderNotAllowed
from app.domain.enums import AIProviderName
from app.domain.modes import capabilities_for
from app.domain.ports import AIProvider, AIRequest, AIResponse, SecretProvider
from app.intelligence.providers.base import Sleep
from app.intelligence.providers.mock import MockAIProvider
from app.intelligence.tokens import approx_token_count

logger = logging.getLogger(__name__)


class DisabledAIProvider:
    """Placeholder for modes where AI must not run (READ_ONLY). Always refuses."""

    name = "disabled"
    model = "none"

    def count_tokens(self, text: str) -> int:
        return approx_token_count(text)

    async def generate_structured[S: BaseModel](
        self, request: AIRequest, schema: type[S]
    ) -> AIResponse[S]:
        raise ModeViolation("AI analysis is disabled in the current operating mode")


def check_provider_allowed(settings: Settings, provider: AIProviderName) -> None:
    if provider == AIProviderName.MOCK:
        return
    if provider not in settings.ai_provider_allowlist:
        raise ProviderNotAllowed(f"AI provider '{provider.value}' is not in the allowlist")
    if not capabilities_for(settings.mode).use_real_ai:
        raise ProviderNotAllowed(
            f"AI provider '{provider.value}' is not permitted in {settings.mode.value} mode"
        )


def _key_loader(secrets: SecretProvider, secret_name: str) -> Callable[[], Awaitable[str]]:
    async def load() -> str:
        return await secrets.get_secret(secret_name)

    return load


def build_provider(
    settings: Settings,
    provider: AIProviderName,
    model: str,
    *,
    secrets: SecretProvider,
    sleep: Sleep = asyncio.sleep,
) -> AIProvider:
    """Build one provider after enforcing the allowlist and mode rules."""
    check_provider_allowed(settings, provider)
    timeout = settings.ai_timeout_seconds
    retries = settings.ai_max_retries
    temperature = settings.ai_temperature
    if provider == AIProviderName.MOCK:
        return MockAIProvider(model=model)
    if provider == AIProviderName.OPENAI:
        from app.intelligence.providers.openai import OpenAIProvider

        return OpenAIProvider(
            model=model,
            api_key_loader=_key_loader(secrets, settings.openai_api_key_secret_name),
            timeout_seconds=timeout,
            max_retries=retries,
            temperature=temperature,
            send_temperature=settings.ai_send_temperature,
            sleep=sleep,
        )
    if provider == AIProviderName.ANTHROPIC:
        from app.intelligence.providers.anthropic import STRUCTURED_MODES, AnthropicProvider

        mode = settings.anthropic_structured_mode
        if mode not in STRUCTURED_MODES:
            raise ConfigurationError(
                f"ORCA_ANTHROPIC_STRUCTURED_MODE must be one of {', '.join(STRUCTURED_MODES)}"
            )
        return AnthropicProvider(
            model=model,
            structured_mode=mode,
            api_key_loader=_key_loader(secrets, settings.anthropic_api_key_secret_name),
            timeout_seconds=timeout,
            max_retries=retries,
            temperature=temperature,
            send_temperature=settings.ai_send_temperature,
            sleep=sleep,
        )
    if provider == AIProviderName.VERTEX_GEMINI:
        from app.intelligence.providers.vertex_gemini import (
            VertexGeminiProvider,
        )

        return VertexGeminiProvider(
            model=model,
            project=settings.gcp_project_id,
            location=settings.vertex_location,
            timeout_seconds=timeout,
            max_retries=retries,
            temperature=temperature,
            send_temperature=settings.ai_send_temperature,
            sleep=sleep,
        )
    raise ProviderNotAllowed(f"unknown AI provider '{provider}'")  # pragma: no cover


def build_providers(
    settings: Settings, *, secrets: SecretProvider, sleep: Sleep = asyncio.sleep
) -> tuple[AIProvider, AIProvider | None]:
    """Return ``(primary, fallback_or_None)`` for the current settings and mode."""
    caps = capabilities_for(settings.mode)
    if not caps.run_ai:
        logger.info("ai disabled by mode", extra={"mode": settings.mode.value})
        return DisabledAIProvider(), None
    primary = build_provider(
        settings, settings.ai_provider, settings.ai_model, secrets=secrets, sleep=sleep
    )
    fallback: AIProvider | None = None
    if settings.ai_fallback_provider is not None:
        fb = settings.ai_fallback_provider
        if fb != AIProviderName.MOCK and fb not in settings.ai_provider_allowlist:
            raise ProviderNotAllowed("AI fallback provider must be explicitly allowlisted")
        fallback = build_provider(
            settings, fb, settings.ai_fallback_model or settings.ai_model,
            secrets=secrets, sleep=sleep,
        )
    logger.info(
        "ai providers configured",
        extra={"provider": primary.name, "model": primary.model,
               "fallback": fallback.name if fallback else None},
    )
    return primary, fallback
