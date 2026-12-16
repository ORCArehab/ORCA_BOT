"""Container entry point for the AI layer (see docs/ARCHITECTURE.md §8)."""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.domain.ports import Clock, MeetingAnalyzer, SecretProvider
from app.intelligence.analyzer import TranscriptAnalyzer
from app.intelligence.pricing import PriceTable
from app.intelligence.providers.registry import build_providers


def build_analyzer(
    settings: Settings,
    *,
    secrets: SecretProvider,
    clock: Clock,
    http: Any = None,
    price_table: PriceTable | None = None,
) -> MeetingAnalyzer:
    """Build the configured analyzer.

    Enforces the provider allowlist / mode rules (raises ``ProviderNotAllowed``). ``http`` is
    accepted for interface uniformity but not used: provider SDKs manage their own HTTP
    clients (with SDK retries disabled; bounded retries are applied by the providers). API keys
    are read lazily from ``secrets`` on first use, never at build time.
    """
    del http  # unused by design (see docstring)
    primary, fallback = build_providers(settings, secrets=secrets)
    return TranscriptAnalyzer(
        primary, settings, clock, fallback=fallback,
        price_table=price_table or PriceTable.from_settings(settings.ai_price_table_json),
    )
