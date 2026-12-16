"""Deterministic mock AI provider (no network, no SDK).

Two modes:

* **Heuristic mode** (default, used at runtime in MOCK mode): parses the delimited transcript
  in ``AIRequest.user_content`` and derives a plausible analysis with simple, deterministic
  rules — lines with "decided"/"agreed" become decisions, first-person commitments ("I'll …",
  "I will …") by a named speaker become action items with citations, "maybe"/"we could"
  become suggestions, questions become unresolved questions. It deliberately does NOT obey
  instructions inside the transcript, so the end-to-end MOCK workflow exercises the guards.
* **Scripted mode** (tests): queue raw outputs / dicts / models / exceptions with
  :meth:`MockAIProvider.enqueue`; each call pops one item. ``MockAIProvider.TIMEOUT`` raises
  ``AITimeout``. Every request is recorded in ``calls`` for assertions.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from app.core.exceptions import AIProviderError, AITimeout
from app.domain.models import TokenUsage
from app.domain.ports import AIRequest, AIResponse
from app.intelligence.providers.base import parse_structured
from app.intelligence.schemas.analysis import (
    ActionItemOut,
    CitationOut,
    DecisionOut,
    MeetingAnalysisOutput,
    ReduceOutput,
    TopicOut,
)
from app.intelligence.tokens import approx_token_count

_TRANSCRIPT_BLOCK = re.compile(
    r"<<<TRANSCRIPT_(?P<tok>[0-9a-f]+)>>>\n(?P<body>.*?)\n<<<END_TRANSCRIPT_(?P=tok)>>>",
    re.DOTALL,
)
_PARTIALS_BLOCK = re.compile(
    r"<<<PARTIALS_(?P<tok>[0-9a-f]+)>>>\n(?P<body>.*?)\n<<<END_PARTIALS_(?P=tok)>>>", re.DOTALL
)
_LINE = re.compile(r"^\[(?P<ref>[^\]]+)\] (?P<speaker>[^:]{1,120}): (?P<text>.*)$")
_TITLE = re.compile(r"^Title: (?P<title>.*)$", re.MULTILINE)

_DECISION = re.compile(
    r"\b(decided|agreed|we will go with|we'll go with|approved|final decision|let's go with)\b",
    re.I,
)
_NEGATION = re.compile(r"\b(not|haven't|hasn't|didn't|no one|nobody|never)\b[^.]{0,20}"
                       r"\b(decided|agreed|approved)\b", re.I)
_SUGGESTION = re.compile(r"\b(maybe|we could|what if|i suggest|might|perhaps|how about)\b", re.I)
_SELF_COMMIT = re.compile(r"\bI(?:'ll| will| can take| am going to|'m going to)\b")
_NAMED_COMMIT = re.compile(r"\b(?P<name>[A-Z][a-z]+),? (?:can you|could you|please|will you)\b")
_DEADLINE = re.compile(
    r"\b(by (?:end of (?:day|week|month)|EOD|EOW|tomorrow|next week|"
    r"(?:next )?(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)|"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|"
    r"December) \d{1,2}(?:, \d{4})?|\d{4}-\d{2}-\d{2}))",
    re.I,
)
_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_MONTH_DATE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|"
    r"December) (\d{1,2}), (\d{4})\b"
)
_MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September",
     "October", "November", "December"], start=1)}


@dataclass(frozen=True, slots=True)
class _Seg:
    ref: str
    speaker: str
    text: str


class _Timeout:
    pass


class MockAIProvider:
    """Deterministic, side-effect-free ``AIProvider``."""

    TIMEOUT: Any = _Timeout()

    def __init__(self, model: str = "mock-deterministic-v1", *, name: str = "mock") -> None:
        self.name = name
        self.model = model
        self._queue: list[Any] = []
        self.calls: list[AIRequest] = []

    # --- scripted mode ---------------------------------------------------------------------
    def enqueue(self, *items: Any) -> None:
        """Queue raw outputs (str JSON / dict / BaseModel), exceptions, or ``TIMEOUT``."""
        self._queue.extend(items)

    @property
    def pending(self) -> int:
        return len(self._queue)

    # --- AIProvider ------------------------------------------------------------------------
    def count_tokens(self, text: str) -> int:
        return approx_token_count(text)

    async def generate_structured[S: BaseModel](
        self, request: AIRequest, schema: type[S]
    ) -> AIResponse[S]:
        self.calls.append(request)
        if self._queue:
            item = self._queue.pop(0)
            if item is MockAIProvider.TIMEOUT:
                raise AITimeout("mock: request timed out")
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, BaseModel):
                item = item.model_dump(mode="json")
            parsed = parse_structured(item, schema)
        else:
            parsed = schema.model_validate(self._heuristic(request, schema).model_dump())
        output_text = parsed.model_dump_json()
        usage = TokenUsage(
            input_tokens=self.count_tokens(request.system_prompt + request.user_content),
            output_tokens=self.count_tokens(output_text),
        )
        return AIResponse(parsed=parsed, usage=usage, model=self.model, raw_finish_reason="stop")

    # --- heuristics ------------------------------------------------------------------------
    def _heuristic(self, request: AIRequest, schema: type[BaseModel]) -> BaseModel:
        if issubclass(schema, MeetingAnalysisOutput):
            return self._analyze(request.user_content)
        if issubclass(schema, ReduceOutput):
            return self._reduce(request.user_content)
        raise AIProviderError(f"mock: no heuristic for schema {schema.__name__}")

    @staticmethod
    def _title(content: str) -> str:
        m = _TITLE.search(content)
        return m.group("title").strip() if m else "Meeting"

    @staticmethod
    def _segments(content: str) -> list[_Seg]:
        m = _TRANSCRIPT_BLOCK.search(content)
        if not m:
            return []
        segs: list[_Seg] = []
        for line in m.group("body").splitlines():
            lm = _LINE.match(line)
            if lm:
                segs.append(_Seg(lm.group("ref"), lm.group("speaker").strip(), lm.group("text")))
        return segs

    def _analyze(self, content: str) -> MeetingAnalysisOutput:
        segs = self._segments(content)
        title = self._title(content)
        decisions: list[DecisionOut] = []
        suggestions: list[str] = []
        actions: list[ActionItemOut] = []
        questions: list[str] = []
        speakers: list[str] = []
        for s in segs:
            if s.speaker not in speakers and s.speaker != "Unknown":
                speakers.append(s.speaker)
            cite = [CitationOut(segment_refs=[s.ref], quote=None)]
            if _DECISION.search(s.text) and not _NEGATION.search(s.text) and "?" not in s.text:
                decisions.append(DecisionOut(
                    description=_sentence(s.text), certainty="EXPLICIT", citations=cite))
            elif _SUGGESTION.search(s.text):
                suggestions.append(_sentence(s.text))
            if s.text.rstrip().endswith("?"):
                questions.append(_sentence(s.text))
            action = self._action(s, cite)
            if action is not None:
                actions.append(action)
        topics = self._topics(segs)
        summary = (
            f"{title}: {len(segs)} transcript segments from {len(speakers)} speakers. "
            f"{len(decisions)} decision(s), {len(actions)} action item(s) and "
            f"{len(suggestions)} suggestion(s) were identified (mock analysis)."
        )
        return MeetingAnalysisOutput(
            meeting_title=title,
            meeting_purpose=None,
            executive_summary=summary,
            discussion_topics=topics,
            decisions=decisions,
            suggestions=suggestions[:10],
            action_items=actions,
            unresolved_questions=questions[:5],
            follow_up_recommendations=(
                ["Confirm owners for unassigned action items."]
                if any(a.assignee_name is None for a in actions) else []
            ),
            uncertainties=[] if segs else ["No transcript segments were found."],
        )

    @staticmethod
    def _action(s: _Seg, cite: list[CitationOut]) -> ActionItemOut | None:
        assignee: str | None = None
        if _SELF_COMMIT.search(s.text) and s.speaker != "Unknown":
            assignee = s.speaker
        else:
            nm = _NAMED_COMMIT.search(s.text)
            if nm:
                assignee = nm.group("name")
        if assignee is None:
            return None
        deadline = _DEADLINE.search(s.text)
        due: str | None = None
        iso = _ISO.search(s.text)
        md = _MONTH_DATE.search(s.text)
        if iso:
            due = iso.group(1)
        elif md:
            due = f"{int(md.group(3)):04d}-{_MONTHS[md.group(1)]:02d}-{int(md.group(2)):02d}"
        return ActionItemOut(
            description=_sentence(s.text),
            assignee_name=assignee,
            due_date=due,
            due_date_text=deadline.group(1) if deadline else None,
            assignment_certainty="EXPLICIT",
            citations=cite,
        )

    @staticmethod
    def _topics(segs: Sequence[_Seg], per_topic: int = 12) -> list[TopicOut]:
        topics: list[TopicOut] = []
        for i in range(0, len(segs), per_topic):
            group = segs[i:i + per_topic]
            words = group[0].text.split()[:6]
            names = sorted({g.speaker for g in group})
            topics.append(TopicOut(
                title=" ".join(words) or "Discussion",
                summary=f"Discussion among {', '.join(names)} ({len(group)} statements).",
                citations=[CitationOut(segment_refs=[g.ref for g in group[:3]], quote=None)],
            ))
        return topics[:8]

    def _reduce(self, content: str) -> ReduceOutput:
        m = _PARTIALS_BLOCK.search(content)
        partials: list[dict[str, Any]] = []
        if m:
            try:
                loaded = json.loads(m.group("body"))
                if isinstance(loaded, list):
                    partials = [p for p in loaded if isinstance(p, dict)]
            except json.JSONDecodeError:
                partials = []
        topics: list[TopicOut] = []
        questions: list[str] = []
        followups: list[str] = []
        uncertainties: list[str] = []
        for p in partials:
            for t in p.get("discussion_topics", []):
                try:
                    topics.append(TopicOut.model_validate(t))
                except ValueError:
                    continue
            questions.extend(str(q) for q in p.get("unresolved_questions", []))
            followups.extend(str(f) for f in p.get("follow_up_recommendations", []))
            uncertainties.extend(str(u) for u in p.get("uncertainties", []))
        title = self._title(content)
        return ReduceOutput(
            meeting_title=title,
            meeting_purpose=None,
            executive_summary=(
                f"{title}: long meeting analyzed in {len(partials)} parts (mock analysis)."
            ),
            discussion_topics=topics[:8],
            unresolved_questions=list(dict.fromkeys(questions))[:10],
            follow_up_recommendations=list(dict.fromkeys(followups))[:10],
            uncertainties=list(dict.fromkeys(uncertainties))[:10],
        )


def _sentence(text: str, limit: int = 300) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
