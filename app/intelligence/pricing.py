"""Estimated AI cost tracking.

Prices are CONFIGURATION, expressed in USD per 1,000,000 tokens, keyed by
``(provider, model)``. **Verify current pricing on each provider's official pricing page before
relying on these numbers** — prices change, differ by region/endpoint/tier (batch, priority,
long-context), and may be governed by an enterprise agreement.

The built-in table only contains the mock provider (cost 0). Real prices are supplied via
``PriceTable.from_mapping`` / ``PriceTable.from_json`` (see docs/AI_PROVIDERS.md for an
example). An unknown model yields cost 0 and a warning so that missing pricing is visible
rather than silently wrong.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field

from app.core.exceptions import ConfigurationError
from app.domain.models import TokenUsage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_per_1m: float
    output_per_1m: float


@dataclass(frozen=True, slots=True)
class CostEstimate:
    usd: float
    known: bool


@dataclass(slots=True)
class PriceTable:
    prices: dict[tuple[str, str], ModelPrice] = field(default_factory=dict)

    @classmethod
    def default(cls) -> PriceTable:
        return cls({("mock", "*"): ModelPrice(0.0, 0.0)})

    @classmethod
    def from_mapping(cls, data: Mapping[str, Mapping[str, Mapping[str, float]]]) -> PriceTable:
        """``{"openai": {"<model>": {"input_per_1m": 1.0, "output_per_1m": 2.0}}}``.
        A model key of ``"*"`` applies to every model of that provider."""
        table = cls.default()
        for provider, models in data.items():
            for model, p in models.items():
                inp, out = float(p["input_per_1m"]), float(p["output_per_1m"])
                if inp < 0 or out < 0:
                    raise ValueError("prices must be non-negative")
                table.prices[(provider, model)] = ModelPrice(inp, out)
        return table

    @classmethod
    def from_json(cls, raw: str) -> PriceTable:
        """Accepts either the settings format ``{"<model>": {"input_per_1m": x,
        "output_per_1m": y}}`` (any provider) or the provider-keyed format accepted by
        :meth:`from_mapping`. Empty string -> default table."""
        if not raw.strip():
            return cls.default()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("price table JSON must be an object")
        if all(isinstance(v, dict) and "input_per_1m" in v for v in data.values()):
            return cls.from_mapping({"*": data})
        return cls.from_mapping(data)

    @classmethod
    def from_settings(cls, raw: str | None) -> PriceTable:
        """Build from ``Settings.ai_price_table_json``; invalid JSON -> ConfigurationError."""
        try:
            return cls.from_json(raw or "")
        except (ValueError, KeyError, TypeError) as exc:
            raise ConfigurationError("ORCA_AI_PRICE_TABLE_JSON is invalid") from exc

    def lookup(self, provider: str, model: str) -> ModelPrice | None:
        return (
            self.prices.get((provider, model))
            or self.prices.get(("*", model))
            or self.prices.get((provider, "*"))
        )

    def estimate(self, provider: str, model: str, usage: TokenUsage) -> CostEstimate:
        price = self.lookup(provider, model)
        if price is None:
            logger.warning("ai pricing unknown for model; cost recorded as 0",
                           extra={"provider": provider, "model": model})
            return CostEstimate(0.0, known=False)
        usd = (usage.input_tokens * price.input_per_1m
               + usage.output_tokens * price.output_per_1m) / 1_000_000
        return CostEstimate(round(usd, 6), known=True)
