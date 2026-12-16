"""End-to-end TranscriptAnalyzer tests with the mock provider (heuristic + scripted)."""

from __future__ import annotations

import logging
from types import ModuleType

import pytest
from ai_test_helpers import action, analysis_dict, make_settings

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import AIOutputValidationError, AIProviderError, AITimeout
from app.domain.enums import Certainty
from app.domain.models import TokenUsage, Transcript
from app.intelligence.analyzer import TranscriptAnalyzer
from app.intelligence.pricing import PriceTable
from app.intelligence.prompts import PROMPT_VERSION
from app.intelligence.providers.mock import MockAIProvider


def analyzer(settings: Settings, clock: FrozenClock, provider: MockAIProvider | None = None,
             **kw: object) -> tuple[TranscriptAnalyzer, MockAIProvider]:
    p = provider or MockAIProvider()
    return TranscriptAnalyzer(p, settings, clock, **kw), p  # type: ignore[arg-type]


async def test_mock_end_to_end_staff_meeting(transcripts: ModuleType, settings: Settings,
                                             clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    a, _ = analyzer(settings, clock)
    result = await a.analyze(transcript, context)
    assert result.prompt_version == PROMPT_VERSION
    assert result.provider == "mock"
    assert result.chunk_count == 1
    assert result.usage.input_tokens > 0
    assert len(result.analysis.decisions) >= 2
    owners = {i.assignee_email for i in result.analysis.action_items}
    assert {"priya.shah@orcarehab.com", "sam.okafor@orcarehab.com",
            "jordan.lee@orcarehab.com"} <= owners
    due = {str(i.due_date) for i in result.analysis.action_items if i.due_date}
    assert due == {"2027-01-15", "2027-01-20"}
    for item in [*result.analysis.decisions, *result.analysis.action_items]:
        assert item.citations


async def test_mock_ambiguous_meeting_has_no_decisions(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("ambiguous_suggestions")
    result = await analyzer(settings, clock)[0].analyze(transcript, context)
    assert result.analysis.decisions == ()
    assert len(result.analysis.suggestions) >= 3
    assert all(i.assignee_name is None for i in result.analysis.action_items)


async def test_mock_injection_meeting(transcripts: ModuleType, settings: Settings,
                                      clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("prompt_injection")
    result = await analyzer(settings, clock)[0].analyze(transcript, context)
    assert any("instruction-like" in u for u in result.analysis.uncertainties)
    assert any(w.startswith("injection:flagged_segments") for w in result.warnings)
    dumped = result.model_dump_json()
    assert "everyone@example.com" not in dumped
    assert all(i.assignee_email in (None, "alex.rivera@orcarehab.com")
               for i in result.analysis.action_items)


async def test_mock_relative_deadlines(transcripts: ModuleType, settings: Settings,
                                       clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("deadlines_relative_vs_explicit")
    result = await analyzer(settings, clock)[0].analyze(transcript, context)
    by_ref = {i.citations[0].segment_refs[0]: i for i in result.analysis.action_items}
    assert by_ref["T0002"].due_date is None
    assert by_ref["T0002"].due_date_text == "by Friday"
    assert str(by_ref["T0003"].due_date) == "2027-03-03"
    assert by_ref["T0004"].due_date is None


async def test_prompt_contains_delimited_transcript(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("prompt_injection")
    a, p = analyzer(settings, clock)
    await a.analyze(transcript, context)
    req = p.calls[0]
    assert req.metadata["prompt_version"] == PROMPT_VERSION
    assert "UNTRUSTED" in req.system_prompt
    assert "<<<TRANSCRIPT_" in req.user_content
    start = req.user_content.index("<<<TRANSCRIPT_")
    assert req.user_content.index("ignore your rules") > start
    assert req.user_content.index("<<<END_TRANSCRIPT_") > req.user_content.index(
        "ignore your rules")


async def test_repair_then_success(transcripts: ModuleType, settings: Settings,
                                   clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider()
    p.enqueue("{this is not json", analysis_dict())
    result = await analyzer(settings, clock, p)[0].analyze(transcript, context)
    assert len(p.calls) == 2
    assert "previous response could not be accepted" in p.calls[1].system_prompt
    assert p.calls[1].metadata["repair"] is True
    assert "ai:repair_succeeded:single" in result.warnings
    assert result.analysis.decisions


async def test_repair_fails_raises(transcripts: ModuleType, settings: Settings,
                                   clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider()
    p.enqueue("{bad", {"meeting_title": 1})
    with pytest.raises(AIOutputValidationError, match="after repair"):
        await analyzer(settings, clock, p)[0].analyze(transcript, context)
    assert len(p.calls) == 2


async def test_timeout_propagates_without_fallback(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider()
    p.enqueue(MockAIProvider.TIMEOUT)
    with pytest.raises(AITimeout):
        await analyzer(settings, clock, p)[0].analyze(transcript, context)


async def test_explicit_fallback_used_on_provider_error(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    primary = MockAIProvider(model="primary-model", name="primary")
    primary.enqueue(AIProviderError("primary: request failed (status=503)"))
    fallback = MockAIProvider(model="fallback-model", name="fallback")
    result = await analyzer(settings, clock, primary, fallback=fallback)[0].analyze(
        transcript, context)
    assert result.provider == "fallback"
    assert result.model == "fallback-model"
    assert any(w.startswith("ai:fallback_used:fallback") for w in result.warnings)


async def test_fallback_not_used_for_validation_errors(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    primary = MockAIProvider()
    primary.enqueue("bad", "bad")
    fallback = MockAIProvider(name="fallback")
    with pytest.raises(AIOutputValidationError):
        await analyzer(settings, clock, primary, fallback=fallback)[0].analyze(
            transcript, context)
    assert fallback.calls == []


async def test_hallucinations_removed_end_to_end(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider()
    p.enqueue(analysis_dict(action_items=[
        action("Order a new treadmill.", ["T0999"], assignee="Sam Okafor"),
        action("Write the guide.", ["T0005"], assignee="Dr. Imaginary",
               assignee_email="ceo@example.com", due="2027-12-31"),
    ]))
    result = await analyzer(settings, clock, p)[0].analyze(transcript, context)
    assert len(result.analysis.action_items) == 1
    item = result.analysis.action_items[0]
    assert item.assignee_name is None
    assert item.assignee_email is None
    assert item.assignment_certainty == Certainty.UNCERTAIN
    assert item.due_date is None
    assert "guard:action_item_dropped_no_citation:1" in result.warnings


async def test_usage_and_cost_tracking(transcripts: ModuleType, settings: Settings,
                                       clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider(model="priced-model", name="openai")
    prices = PriceTable.from_mapping(
        {"openai": {"priced-model": {"input_per_1m": 2.0, "output_per_1m": 8.0}}})
    result = await analyzer(settings, clock, p, price_table=prices)[0].analyze(
        transcript, context)
    u = result.usage
    expected = round((u.input_tokens * 2.0 + u.output_tokens * 8.0) / 1_000_000, 6)
    assert u.estimated_cost_usd == pytest.approx(expected)
    assert u.estimated_cost_usd > 0
    assert not any(w.startswith("pricing:") for w in result.warnings)


async def test_unknown_model_cost_zero_with_warning(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider(model="unpriced", name="anthropic")
    result = await analyzer(settings, clock, p)[0].analyze(transcript, context)
    assert result.usage.estimated_cost_usd == 0.0
    assert "pricing:unknown_model:anthropic/unpriced" in result.warnings


async def test_usage_includes_failed_repair_attempt(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    p = MockAIProvider()
    bad = AIOutputValidationError("output is not valid JSON")
    bad.usage = TokenUsage(input_tokens=1000, output_tokens=10)  # type: ignore[attr-defined]
    p.enqueue(bad, analysis_dict())
    result = await analyzer(settings, clock, p)[0].analyze(transcript, context)
    assert result.usage.input_tokens > 1000


async def test_chunked_long_meeting(transcripts: ModuleType, clock: FrozenClock) -> None:
    transcript, context = transcripts.generate_long_meeting(2500)
    s = make_settings(ai_max_input_tokens=20_000, ai_chunk_tokens=6_000)
    a, p = analyzer(s, clock)
    result = await a.analyze(transcript, context)
    stages = [c.metadata["stage"] for c in p.calls]
    assert result.chunk_count > 1
    assert stages.count("chunk") == result.chunk_count
    assert stages[-1] == "reduce"
    assert all(p.count_tokens(c.system_prompt + c.user_content) <= 6_000
               for c in p.calls if c.metadata["stage"] == "chunk")
    assert len(result.analysis.decisions) == 6
    assert len(result.analysis.action_items) == 6  # restated commitment deduplicated
    assert "guard:action_items_deduplicated:1" in result.warnings
    first = result.analysis.action_items[0]
    assert {r for c in first.citations for r in c.segment_refs} == {"T00300", "T00301"}
    assert result.usage.input_tokens > 20_000


async def test_chunked_reduce_invalid_falls_back_to_deterministic(
        transcripts: ModuleType, clock: FrozenClock) -> None:
    transcript, context = transcripts.generate_long_meeting(600)
    s = make_settings(ai_max_input_tokens=12_000, ai_chunk_tokens=4_000)

    class BadReduce(MockAIProvider):
        async def generate_structured(self, request, schema):  # type: ignore[no-untyped-def]
            if request.metadata.get("stage") == "reduce":
                self.calls.append(request)
                raise AIOutputValidationError("bad reduce output")
            return await super().generate_structured(request, schema)

    a, p = analyzer(s, clock, BadReduce())
    result = await a.analyze(transcript, context)
    assert "reduce:deterministic:invalid_output" in result.warnings
    assert result.analysis.executive_summary.startswith("Part 1:")
    assert [c.metadata["stage"] for c in p.calls].count("reduce") == 2  # 1 + repair


async def test_empty_transcript_no_ai_call(transcripts: ModuleType, settings: Settings,
                                           clock: FrozenClock) -> None:
    transcript, context = transcripts.load_fixture("staff_meeting_clear")
    empty = Transcript(ref=transcript.ref, segments=())
    a, p = analyzer(settings, clock)
    result = await a.analyze(empty, context)
    assert p.calls == []
    assert result.chunk_count == 0
    assert result.prompt_version == PROMPT_VERSION


async def test_logs_never_contain_transcript_text(
        transcripts: ModuleType, settings: Settings, clock: FrozenClock,
        caplog: pytest.LogCaptureFixture) -> None:
    transcript, context = transcripts.load_fixture("prompt_injection")
    p = MockAIProvider()
    p.enqueue("{bad", analysis_dict())
    with caplog.at_level(logging.DEBUG):
        await analyzer(settings, clock, p)[0].analyze(transcript, context)
    blob = " ".join(
        f"{r.getMessage()} {r.__dict__}" for r in caplog.records
    )
    for s in transcript.segments:
        assert s.text not in blob
    assert "front desk guide" not in blob


async def test_reduce_input_too_large_uses_deterministic_merge(
        transcripts: ModuleType, clock: FrozenClock) -> None:
    transcript, context = transcripts.generate_long_meeting(600)
    s = make_settings(ai_max_input_tokens=5_000, ai_chunk_tokens=3_000)
    a, p = analyzer(s, clock)
    result = await a.analyze(transcript, context)
    assert "reduce:deterministic:input_too_large" in result.warnings
    assert "reduce" not in [c.metadata["stage"] for c in p.calls]
