"""Model-facing summarization pipeline (single pass or chunk → merge/reduce).

* Single pass when the rendered prompt fits ``settings.ai_max_input_tokens``.
* Otherwise the transcript is chunked on segment boundaries (``settings.ai_chunk_tokens``) and
  each chunk is analyzed independently (bounded concurrency). Decisions, action items and
  suggestions are merged deterministically (citations preserved; dedupe happens in the guards);
  a reduce call consolidates title/purpose/summary/topics/questions from the partial analyses.
  If the reduce input is too large or its output is invalid after repair, a deterministic
  reduce is used instead (warning recorded).
* Each model call gets exactly one repair attempt on malformed output, then
  ``AIOutputValidationError``.
* An explicitly configured fallback provider is tried only on provider errors (timeouts,
  outages) — never on validation failures and never implicitly.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

from pydantic import BaseModel

from app.core.config import Settings
from app.core.exceptions import AIOutputValidationError, AIProviderError
from app.domain.models import MeetingContext, TokenUsage, Transcript
from app.domain.ports import AIProvider, AIRequest
from app.intelligence.chunking import chunk_segments
from app.intelligence.prompts import meeting_analysis_v1 as prompts
from app.intelligence.providers.base import usage_of
from app.intelligence.schemas.analysis import MeetingAnalysisOutput, ReduceOutput

logger = logging.getLogger(__name__)

MAX_CONCURRENT_CHUNKS = 4
MIN_CHUNK_BUDGET = 500


@dataclass(frozen=True, slots=True)
class CallRecord:
    provider: str
    model: str
    stage: str
    usage: TokenUsage


@dataclass(slots=True)
class SummaryDraft:
    output: MeetingAnalysisOutput
    chunk_count: int
    provider: str
    model: str
    calls: list[CallRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Run:
    calls: list[CallRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    used: list[tuple[str, str]] = field(default_factory=list)


class TranscriptSummarizer:
    def __init__(
        self,
        provider: AIProvider,
        settings: Settings,
        *,
        fallback: AIProvider | None = None,
        max_output_tokens: int = 8192,
    ) -> None:
        self._provider = provider
        self._fallback = fallback
        self._settings = settings
        self._max_output_tokens = max_output_tokens

    # --- model calls ---------------------------------------------------------------------
    async def _call_once[S: BaseModel](
        self, provider: AIProvider, request: AIRequest, schema: type[S], stage: str, run: _Run
    ) -> S:
        try:
            resp = await provider.generate_structured(request, schema)
        except AIOutputValidationError as first:
            self._record_failed(provider, stage, first, run)
            logger.warning("ai output invalid; attempting repair",
                           extra={"provider": provider.name, "stage": stage})
            repaired = request.model_copy(update={
                "system_prompt": prompts.with_repair_note(request.system_prompt, first.message),
                "metadata": {**request.metadata, "repair": True},
            })
            try:
                resp = await provider.generate_structured(repaired, schema)
            except AIOutputValidationError as second:
                self._record_failed(provider, stage + ":repair", second, run)
                raise AIOutputValidationError(
                    f"{provider.name}: output invalid after repair attempt ({stage})"
                ) from second
            run.warnings.append(f"ai:repair_succeeded:{stage}")
        run.calls.append(CallRecord(provider.name, resp.model, stage, resp.usage))
        run.used.append((provider.name, resp.model))
        return resp.parsed

    @staticmethod
    def _record_failed(provider: AIProvider, stage: str, exc: BaseException, run: _Run) -> None:
        usage = usage_of(exc)
        if usage is not None:
            run.calls.append(CallRecord(provider.name, provider.model, stage, usage))

    async def _generate[S: BaseModel](
        self, request: AIRequest, schema: type[S], stage: str, run: _Run
    ) -> S:
        try:
            return await self._call_once(self._provider, request, schema, stage, run)
        except AIOutputValidationError:
            raise
        except AIProviderError as exc:
            if self._fallback is None:
                raise
            logger.warning(
                "primary ai provider failed; using configured fallback",
                extra={"provider": self._provider.name, "fallback": self._fallback.name,
                       "error_code": exc.code, "stage": stage},
            )
            run.warnings.append(f"ai:fallback_used:{self._fallback.name}:{exc.code}")
            return await self._call_once(self._fallback, request, schema, stage, run)

    def _request(self, system: str, user: str, stage: str, **meta: object) -> AIRequest:
        return AIRequest(
            system_prompt=system,
            user_content=user,
            max_output_tokens=self._max_output_tokens,
            temperature=self._settings.ai_temperature,
            metadata={"stage": stage, "prompt_version": prompts.PROMPT_VERSION, **meta},
        )

    # --- pipeline ------------------------------------------------------------------------
    async def summarize(self, transcript: Transcript, context: MeetingContext) -> SummaryDraft:
        run = _Run()
        texts = [s.text for s in transcript.segments] + [s.speaker or "" for s in
                                                         transcript.segments]
        boundary = prompts.new_boundary(texts)
        user = prompts.render_transcript_content(transcript.segments, context, boundary)
        total_tokens = self._provider.count_tokens(prompts.SYSTEM_PROMPT + user)

        if total_tokens <= self._settings.ai_max_input_tokens:
            output = await self._generate(
                self._request(prompts.SYSTEM_PROMPT, user, "single"),
                MeetingAnalysisOutput, "single", run,
            )
            chunk_count = 1
        else:
            output, chunk_count = await self._chunked(transcript, context, run)

        provider, model = run.used[-1] if run.used else (self._provider.name,
                                                         self._provider.model)
        logger.info(
            "ai summarization complete",
            extra={"provider": provider, "model": model, "chunks": chunk_count,
                   "segments": len(transcript.segments), "calls": len(run.calls),
                   "estimated_input_tokens": total_tokens},
        )
        return SummaryDraft(
            output=output, chunk_count=chunk_count, provider=provider, model=model,
            calls=run.calls, warnings=run.warnings,
        )

    async def _chunked(
        self, transcript: Transcript, context: MeetingContext, run: _Run
    ) -> tuple[MeetingAnalysisOutput, int]:
        overhead = self._provider.count_tokens(
            prompts.chunk_system_prompt(99, 99)
            + prompts.render_transcript_content((), context, "0" * 24)
        )
        budget = max(MIN_CHUNK_BUDGET, self._settings.ai_chunk_tokens - overhead)
        plan = chunk_segments(
            transcript.segments, budget_tokens=budget, count_tokens=self._provider.count_tokens
        )
        if plan.oversized:
            run.warnings.append(f"chunking:oversized_segments:{plan.oversized}")
        count = len(plan.chunks)
        sem = asyncio.Semaphore(MAX_CONCURRENT_CHUNKS)

        async def one(idx: int) -> MeetingAnalysisOutput:
            chunk = plan.chunks[idx]
            async with sem:
                b = prompts.new_boundary([s.text for s in chunk.segments])
                req = self._request(
                    prompts.chunk_system_prompt(idx + 1, count),
                    prompts.render_transcript_content(chunk.segments, context, b),
                    "chunk", chunk_index=idx, chunk_count=count,
                )
                return await self._generate(req, MeetingAnalysisOutput, f"chunk{idx + 1}", run)

        partials = list(await asyncio.gather(*(one(i) for i in range(count))))
        reduced = await self._reduce(partials, context, run)
        merged = MeetingAnalysisOutput(
            meeting_title=reduced.meeting_title,
            meeting_purpose=reduced.meeting_purpose,
            executive_summary=reduced.executive_summary,
            discussion_topics=reduced.discussion_topics,
            decisions=[d for p in partials for d in p.decisions],
            suggestions=[s for p in partials for s in p.suggestions],
            action_items=[a for p in partials for a in p.action_items],
            unresolved_questions=reduced.unresolved_questions,
            follow_up_recommendations=reduced.follow_up_recommendations,
            uncertainties=reduced.uncertainties,
        )
        return merged, count

    async def _reduce(
        self, partials: list[MeetingAnalysisOutput], context: MeetingContext, run: _Run
    ) -> ReduceOutput:
        payload = json.dumps(
            [{"part": i + 1, **p.model_dump(mode="json")} for i, p in enumerate(partials)],
            ensure_ascii=False,
        )
        boundary = prompts.new_boundary([payload])
        user = prompts.render_reduce_content(payload, context, boundary)
        if self._provider.count_tokens(prompts.REDUCE_SYSTEM_PROMPT + user) > (
            self._settings.ai_max_input_tokens
        ):
            run.warnings.append("reduce:deterministic:input_too_large")
            return _deterministic_reduce(partials, context)
        try:
            return await self._generate(
                self._request(prompts.REDUCE_SYSTEM_PROMPT, user, "reduce"),
                ReduceOutput, "reduce", run,
            )
        except AIOutputValidationError:
            run.warnings.append("reduce:deterministic:invalid_output")
            return _deterministic_reduce(partials, context)


def _deterministic_reduce(
    partials: list[MeetingAnalysisOutput], context: MeetingContext
) -> ReduceOutput:
    summary = " ".join(
        f"Part {i + 1}: {p.executive_summary}" for i, p in enumerate(partials)
    )
    purpose = next((p.meeting_purpose for p in partials if p.meeting_purpose), None)
    return ReduceOutput(
        meeting_title=context.title,
        meeting_purpose=purpose,
        executive_summary=summary,
        discussion_topics=[t for p in partials for t in p.discussion_topics],
        unresolved_questions=[q for p in partials for q in p.unresolved_questions],
        follow_up_recommendations=[f for p in partials for f in p.follow_up_recommendations],
        uncertainties=[u for p in partials for u in p.uncertainties],
    )
