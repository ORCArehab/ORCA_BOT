from __future__ import annotations

import pytest

from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout
from app.domain.models import TokenUsage
from app.domain.ports import AIProvider, AIRequest
from app.intelligence.pricing import PriceTable
from app.intelligence.providers.mock import MockAIProvider
from app.intelligence.schemas import MeetingAnalysisOutput, ReduceOutput

REQ = AIRequest(system_prompt="s", user_content="no transcript here")


def test_mock_is_ai_provider() -> None:
    assert isinstance(MockAIProvider(), AIProvider)


async def test_mock_scripted_items() -> None:
    p = MockAIProvider()
    p.enqueue(MockAIProvider.TIMEOUT, AIProviderError("boom"), "nope")
    with pytest.raises(AITimeout):
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    with pytest.raises(AIProviderError):
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    with pytest.raises(AIOutputValidationError):
        await p.generate_structured(REQ, MeetingAnalysisOutput)
    assert p.pending == 0
    assert len(p.calls) == 3


async def test_mock_heuristic_without_transcript_is_deterministic() -> None:
    p = MockAIProvider()
    a = await p.generate_structured(REQ, MeetingAnalysisOutput)
    b = await p.generate_structured(REQ, MeetingAnalysisOutput)
    assert a.parsed == b.parsed
    assert a.parsed.uncertainties
    reduce = await p.generate_structured(REQ, ReduceOutput)
    assert reduce.parsed.meeting_title == "Meeting"


def test_price_table() -> None:
    t = PriceTable.from_json(
        '{"vertex_gemini": {"*": {"input_per_1m": 1.0, "output_per_1m": 4.0}}}')
    est = t.estimate("vertex_gemini", "any-model",
                     TokenUsage(input_tokens=1_000_000, output_tokens=500_000))
    assert est.known
    assert est.usd == pytest.approx(3.0)
    assert t.estimate("mock", "x", TokenUsage(input_tokens=10)).usd == 0.0
    unknown = t.estimate("openai", "x", TokenUsage(input_tokens=10))
    assert not unknown.known
    assert unknown.usd == 0.0
    with pytest.raises(ValueError, match="non-negative"):
        PriceTable.from_mapping({"openai": {"m": {"input_per_1m": -1, "output_per_1m": 0}}})
