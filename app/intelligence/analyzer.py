"""``TranscriptAnalyzer`` — the ``MeetingAnalyzer`` implementation.

Pipeline: injection scan → summarization (single pass or chunked) → deterministic guards
→ usage aggregation + estimated cost → :class:`AnalysisResult`.

Logging records only ids, counts, provider/model and token usage — never transcript text,
prompts or model output.
"""

from __future__ import annotations

import logging

from app.core.config import Settings
from app.core.exceptions import ProviderNotAllowed
from app.domain.enums import Sensitivity
from app.domain.models import (
    AnalysisResult,
    MeetingAnalysis,
    MeetingContext,
    TokenUsage,
    Transcript,
)
from app.domain.ports import AIProvider, Clock
from app.intelligence.action_items import apply_guards
from app.intelligence.injection import detect_injection
from app.intelligence.pricing import PriceTable
from app.intelligence.prompts import PROMPT_VERSION
from app.intelligence.summarizer import CallRecord, TranscriptSummarizer

logger = logging.getLogger(__name__)

SENSITIVE_LEVELS = frozenset({Sensitivity.HR, Sensitivity.CLINICAL})


class TranscriptAnalyzer:
    """Implements :class:`app.domain.ports.MeetingAnalyzer`."""

    def __init__(
        self,
        provider: AIProvider,
        settings: Settings,
        clock: Clock,
        *,
        fallback: AIProvider | None = None,
        price_table: PriceTable | None = None,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._clock = clock
        self._prices = price_table or PriceTable.default()
        self._fallback = fallback
        self._summarizer = TranscriptSummarizer(provider, settings, fallback=fallback)

    @property
    def provider(self) -> AIProvider:
        return self._provider

    def _check_sensitivity(self, context: MeetingContext) -> None:
        """HR / CLINICAL meetings may only go to providers in
        ``settings.ai_sensitive_provider_allowlist`` (primary AND fallback). Checked before
        anything is sent to any provider."""
        if context.sensitivity not in SENSITIVE_LEVELS:
            return
        allowed = {str(p) for p in self._settings.ai_sensitive_provider_allowlist}
        providers = [self._provider] + ([self._fallback] if self._fallback else [])
        denied = [p.name for p in providers if p.name not in allowed]
        if denied:
            logger.warning(
                "ai analysis refused for sensitive meeting",
                extra={"meeting_instance_id": str(context.meeting_instance_id),
                       "sensitivity": str(context.sensitivity), "providers": denied},
            )
            raise ProviderNotAllowed(
                f"AI provider(s) {', '.join(denied)} not approved for "
                f"{context.sensitivity} meetings"
            )

    async def analyze(self, transcript: Transcript, context: MeetingContext) -> AnalysisResult:
        self._check_sensitivity(context)
        started = self._clock.now()
        instance_id = str(context.meeting_instance_id)
        if not transcript.segments:
            logger.info("ai analysis skipped: empty transcript",
                        extra={"meeting_instance_id": instance_id})
            return AnalysisResult(
                analysis=MeetingAnalysis(
                    meeting_title=context.title[:300] or "Meeting",
                    executive_summary="The transcript contained no content to summarize.",
                    uncertainties=("The transcript was empty.",),
                ),
                provider=self._provider.name,
                model=self._provider.model,
                prompt_version=PROMPT_VERSION,
                usage=TokenUsage(),
                chunk_count=0,
                warnings=("analysis:empty_transcript",),
            )

        flags = detect_injection(transcript.segments)
        draft = await self._summarizer.summarize(transcript, context)
        analysis, guard_warnings = apply_guards(
            draft.output, transcript, context,
            injection_flags=flags, bot_email=self._settings.bot_email,
        )
        usage, cost_warnings = self._aggregate(draft.calls)
        warnings = (*draft.warnings, *guard_warnings, *cost_warnings)
        elapsed = (self._clock.now() - started).total_seconds()
        logger.info(
            "ai analysis completed",
            extra={
                "meeting_instance_id": instance_id, "provider": draft.provider,
                "model": draft.model, "prompt_version": PROMPT_VERSION,
                "chunks": draft.chunk_count, "segments": len(transcript.segments),
                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                "estimated_cost_usd": usage.estimated_cost_usd,
                "decision_count": len(analysis.decisions),
                "action_item_count": len(analysis.action_items),
                "injection_flags": len(flags), "warnings": len(warnings),
                "elapsed_seconds": round(elapsed, 3),
            },
        )
        return AnalysisResult(
            analysis=analysis,
            provider=draft.provider,
            model=draft.model,
            prompt_version=PROMPT_VERSION,
            usage=usage,
            chunk_count=draft.chunk_count,
            warnings=tuple(warnings),
        )

    def _aggregate(self, calls: list[CallRecord]) -> tuple[TokenUsage, list[str]]:
        total_in = total_out = 0
        cost = 0.0
        unknown: set[str] = set()
        for c in calls:
            total_in += c.usage.input_tokens
            total_out += c.usage.output_tokens
            est = self._prices.estimate(c.provider, c.model, c.usage)
            cost += est.usd
            if not est.known:
                unknown.add(f"{c.provider}/{c.model}")
        warnings = [f"pricing:unknown_model:{m}" for m in sorted(unknown)]
        return (
            TokenUsage(input_tokens=total_in, output_tokens=total_out,
                       estimated_cost_usd=round(cost, 6)),
            warnings,
        )
