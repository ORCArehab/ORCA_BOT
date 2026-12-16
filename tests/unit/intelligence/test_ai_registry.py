from __future__ import annotations

import pytest
from ai_test_helpers import FakeSecrets, make_settings

from app.core.clock import FrozenClock
from app.core.exceptions import ModeViolation, ProviderNotAllowed
from app.domain.enums import AIProviderName as P
from app.domain.enums import OperatingMode as M
from app.domain.ports import AIProvider, AIRequest, MeetingAnalyzer
from app.intelligence.analyzer import TranscriptAnalyzer
from app.intelligence.factory import build_analyzer
from app.intelligence.providers.anthropic import AnthropicProvider
from app.intelligence.providers.mock import MockAIProvider
from app.intelligence.providers.openai import OpenAIProvider
from app.intelligence.providers.registry import (
    DisabledAIProvider,
    build_provider,
    build_providers,
)
from app.intelligence.providers.vertex_gemini import VertexGeminiProvider
from app.intelligence.schemas import MeetingAnalysisOutput


def preview(**kw: object) -> object:
    return make_settings(mode=M.PREVIEW, environment="staging", **kw)


def test_mock_always_allowed() -> None:
    primary, fallback = build_providers(make_settings(), secrets=FakeSecrets())
    assert isinstance(primary, MockAIProvider)
    assert isinstance(primary, AIProvider)
    assert fallback is None


@pytest.mark.parametrize(("name", "cls"), [
    (P.OPENAI, OpenAIProvider), (P.ANTHROPIC, AnthropicProvider),
    (P.VERTEX_GEMINI, VertexGeminiProvider),
])
def test_real_provider_built_when_allowlisted_and_mode_allows(name: P, cls: type) -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging", ai_provider=name,
                      ai_model="example-model", ai_provider_allowlist=[name])
    secrets = FakeSecrets()
    primary, _ = build_providers(s, secrets=secrets)
    assert isinstance(primary, cls)
    assert primary.model == "example-model"
    assert secrets.requested == []  # keys are loaded lazily, never at build time


def test_provider_not_in_allowlist_refused() -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging",
                      ai_provider_allowlist=[P.MOCK, P.ANTHROPIC])
    with pytest.raises(ProviderNotAllowed):
        build_provider(s, P.OPENAI, "m", secrets=FakeSecrets())


def test_real_provider_refused_in_mock_mode() -> None:
    s = make_settings(mode=M.MOCK, ai_provider=P.OPENAI, ai_provider_allowlist=[P.OPENAI])
    with pytest.raises(ProviderNotAllowed):
        build_providers(s, secrets=FakeSecrets())


async def test_read_only_mode_disables_ai() -> None:
    s = make_settings(mode=M.READ_ONLY, environment="staging", ai_provider=P.OPENAI,
                      ai_provider_allowlist=[P.OPENAI])
    primary, fallback = build_providers(s, secrets=FakeSecrets())
    assert isinstance(primary, DisabledAIProvider)
    assert fallback is None
    with pytest.raises(ModeViolation):
        await primary.generate_structured(AIRequest(system_prompt="s", user_content="u"),
                                          MeetingAnalysisOutput)


def test_no_implicit_fallback() -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging", ai_provider=P.OPENAI,
                      ai_provider_allowlist=[P.OPENAI, P.ANTHROPIC])
    _, fallback = build_providers(s, secrets=FakeSecrets())
    assert fallback is None


def test_explicit_allowlisted_fallback_built() -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging", ai_provider=P.OPENAI,
                      ai_provider_allowlist=[P.OPENAI, P.ANTHROPIC],
                      ai_fallback_provider=P.ANTHROPIC, ai_fallback_model="fb-model")
    primary, fallback = build_providers(s, secrets=FakeSecrets())
    assert isinstance(primary, OpenAIProvider)
    assert isinstance(fallback, AnthropicProvider)
    assert fallback.model == "fb-model"


def test_fallback_not_allowlisted_refused() -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging", ai_provider=P.OPENAI,
                      ai_provider_allowlist=[P.OPENAI])
    # Settings itself rejects this combination; the registry re-checks defensively.
    object.__setattr__(s, "ai_fallback_provider", P.ANTHROPIC)
    with pytest.raises(ProviderNotAllowed):
        build_providers(s, secrets=FakeSecrets())


def test_registry_rechecks_allowlist_even_if_settings_mutated() -> None:
    s = make_settings(mode=M.PREVIEW, environment="staging")
    object.__setattr__(s, "ai_provider", P.OPENAI)
    with pytest.raises(ProviderNotAllowed):
        build_providers(s, secrets=FakeSecrets())


def test_factory_builds_meeting_analyzer(clock: FrozenClock) -> None:
    analyzer = build_analyzer(make_settings(), secrets=FakeSecrets(), clock=clock, http=None)
    assert isinstance(analyzer, TranscriptAnalyzer)
    typed: MeetingAnalyzer = analyzer
    assert typed is analyzer
    assert isinstance(analyzer.provider, MockAIProvider)
