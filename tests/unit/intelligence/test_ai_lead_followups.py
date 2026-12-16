"""Lead follow-ups: CR-2 settings wiring, CR-3 sensitivity gating, injection review code."""

from __future__ import annotations

from types import ModuleType

import pytest
from ai_test_helpers import FakeSecrets, analysis_dict, make_settings

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import AIOutputValidationError, ConfigurationError, ProviderNotAllowed
from app.domain.enums import AIProviderName as P
from app.domain.enums import OperatingMode as M
from app.domain.enums import Sensitivity
from app.domain.models import TokenUsage
from app.intelligence.analyzer import TranscriptAnalyzer
from app.intelligence.factory import build_analyzer
from app.intelligence.injection import PROMPT_INJECTION_WARNING
from app.intelligence.pricing import PriceTable
from app.intelligence.providers.anthropic import AnthropicProvider
from app.intelligence.providers.mock import MockAIProvider
from app.intelligence.providers.openai import OpenAIProvider
from app.intelligence.providers.registry import build_providers
from app.intelligence.providers.vertex_gemini import VertexGeminiProvider


def test_injection_review_code_is_stable() -> None:
    assert PROMPT_INJECTION_WARNING == "PROMPT_INJECTION_SUSPECTED"


async def test_injection_code_present_only_when_detected(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    a = TranscriptAnalyzer(MockAIProvider(), settings, clock)
    t, c = transcripts.load_fixture("prompt_injection")
    assert PROMPT_INJECTION_WARNING in (await a.analyze(t, c)).warnings
    for clean in ("staff_meeting_clear", "ambiguous_suggestions",
                  "deadlines_relative_vs_explicit"):
        t, c = transcripts.load_fixture(clean)
        assert PROMPT_INJECTION_WARNING not in (await a.analyze(t, c)).warnings


@pytest.mark.parametrize("level", [Sensitivity.HR, Sensitivity.CLINICAL])
async def test_sensitive_meeting_refused_before_any_provider_call(
        transcripts: ModuleType, clock: FrozenClock, level: Sensitivity) -> None:
    t, c = transcripts.load_fixture("staff_meeting_clear")
    c = c.model_copy(update={"sensitivity": level})
    p = MockAIProvider(name="openai", model="m")
    a = TranscriptAnalyzer(p, make_settings(), clock)  # default sensitive allowlist = [mock]
    with pytest.raises(ProviderNotAllowed):
        await a.analyze(t, c)
    assert p.calls == []


async def test_sensitive_meeting_fallback_must_also_be_allowed(
        transcripts: ModuleType, clock: FrozenClock) -> None:
    t, c = transcripts.load_fixture("staff_meeting_clear")
    c = c.model_copy(update={"sensitivity": Sensitivity.CLINICAL})
    primary = MockAIProvider()
    fallback = MockAIProvider(name="anthropic")
    a = TranscriptAnalyzer(primary, make_settings(), clock, fallback=fallback)
    with pytest.raises(ProviderNotAllowed, match="anthropic"):
        await a.analyze(t, c)
    assert primary.calls == []
    assert fallback.calls == []


async def test_sensitive_meeting_allowed_providers(
        transcripts: ModuleType, clock: FrozenClock) -> None:
    t, c = transcripts.load_fixture("staff_meeting_clear")
    hr = c.model_copy(update={"sensitivity": Sensitivity.HR})
    # mock is in the default sensitive allowlist
    assert (await TranscriptAnalyzer(MockAIProvider(), make_settings(), clock).analyze(t, hr))
    # explicitly approved provider
    s = make_settings(ai_sensitive_provider_allowlist=[P.MOCK, P.VERTEX_GEMINI])
    p = MockAIProvider(name="vertex_gemini")
    assert (await TranscriptAnalyzer(p, s, clock).analyze(t, hr)).provider == "vertex_gemini"
    # standard / confidential meetings are not gated
    std = c.model_copy(update={"sensitivity": Sensitivity.CONFIDENTIAL})
    p2 = MockAIProvider(name="openai")
    assert (await TranscriptAnalyzer(p2, make_settings(), clock).analyze(t, std))


def _preview(**kw: object) -> Settings:
    return make_settings(mode=M.PREVIEW, environment="staging", ai_model="example-model", **kw)


@pytest.mark.parametrize("send", [False, True])
def test_send_temperature_wired(send: bool) -> None:
    for name in (P.OPENAI, P.ANTHROPIC, P.VERTEX_GEMINI):
        s = _preview(ai_provider=name, ai_provider_allowlist=[name], ai_send_temperature=send)
        primary, _ = build_providers(s, secrets=FakeSecrets())
        assert isinstance(primary, OpenAIProvider | AnthropicProvider | VertexGeminiProvider)
        assert primary._send_temperature is send


def test_anthropic_structured_mode_wired() -> None:
    s = _preview(ai_provider=P.ANTHROPIC, ai_provider_allowlist=[P.ANTHROPIC],
                 anthropic_structured_mode="tool")
    primary, _ = build_providers(s, secrets=FakeSecrets())
    assert isinstance(primary, AnthropicProvider)
    assert primary._mode == "tool"
    bad = _preview(ai_provider=P.ANTHROPIC, ai_provider_allowlist=[P.ANTHROPIC])
    object.__setattr__(bad, "anthropic_structured_mode", "json")
    with pytest.raises(ConfigurationError):
        build_providers(bad, secrets=FakeSecrets())


def test_price_table_from_settings_format() -> None:
    t = PriceTable.from_settings('{"example-model": {"input_per_1m": 1.5, "output_per_1m": 6}}')
    est = t.estimate("openai", "example-model",
                     TokenUsage(input_tokens=2_000_000, output_tokens=1_000_000))
    assert est.known
    assert est.usd == pytest.approx(9.0)
    assert not t.estimate("openai", "other", TokenUsage(input_tokens=1)).known
    assert PriceTable.from_settings("").estimate("mock", "x", TokenUsage()).known
    with pytest.raises(ConfigurationError):
        PriceTable.from_settings("{not json")
    with pytest.raises(ConfigurationError):
        PriceTable.from_settings('{"m": {"input_per_1m": 1}}')


async def test_factory_uses_settings_price_table(
        transcripts: ModuleType, clock: FrozenClock) -> None:
    s = make_settings(ai_model="mock-deterministic-v1",
                      ai_price_table_json='{"mock-deterministic-v1": '
                                          '{"input_per_1m": 1000, "output_per_1m": 1000}}')
    analyzer = build_analyzer(s, secrets=FakeSecrets(), clock=clock, http=None)
    t, c = transcripts.load_fixture("staff_meeting_clear")
    result = await analyzer.analyze(t, c)
    assert result.usage.estimated_cost_usd > 0  # model-keyed entry applies to any provider


async def test_validation_failure_after_repair_is_not_retryable(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    p = MockAIProvider()
    p.enqueue("{bad", "{still bad")
    t, c = transcripts.load_fixture("staff_meeting_clear")
    with pytest.raises(AIOutputValidationError) as ei:
        await TranscriptAnalyzer(p, settings, clock).analyze(t, c)
    assert ei.value.retryable is False
    assert analysis_dict()  # helper sanity
