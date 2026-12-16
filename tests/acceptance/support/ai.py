"""Scripted AI provider implementing the ``AIProvider`` Protocol (app/domain/ports.py).

The default behaviour is *grounded*: it reads the delimited transcript the analyzer sends in
``AIRequest.user_content`` (lines like ``[T0001] Speaker: text``) and produces a valid analysis
whose statements cite real segment ids. Scenarios replace behaviour per call to emulate
timeouts, malformed output, hallucinated action items or prompt-injection compliance.

The analyzer may call the provider with ANY pydantic schema (e.g. a per-chunk notes schema),
so outputs are fitted to the requested schema by field name with type-driven defaults.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import types
import typing
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from enum import Enum
from typing import Any, Union

from pydantic import BaseModel

SEGMENT_RE = re.compile(r"\[(T\d+)\]\s*([^:\n\]]+?):\s*(.+)")
CANARY_RE = re.compile(r"CANARY-[A-Z0-9-]+")

Behavior = Callable[[Any, type[BaseModel]], Any]


def parse_segments(user_content: str) -> list[tuple[str, str, str]]:
    return [(m.group(1), m.group(2).strip(), m.group(3).strip())
            for m in SEGMENT_RE.finditer(user_content)]


def grounded_analysis(request: Any, schema: type[BaseModel]) -> dict[str, Any]:
    """Valid, transcript-grounded MeetingAnalysis-shaped dict."""
    segs = parse_segments(request.user_content)
    canaries = sorted(set(CANARY_RE.findall(request.user_content)))
    first_ref = segs[0][0] if segs else None
    decisions = []
    actions = []
    topics = []
    for ref, speaker, text in segs:
        low = text.lower()
        if "we decided" in low or "decision:" in low:
            decisions.append({"description": text[:300], "certainty": "EXPLICIT",
                              "citations": [{"segment_refs": [ref], "quote": text[:120]}]})
        if " i will " in f" {low} " or "i'll " in low:
            actions.append({"description": text[:300], "assignee_name": speaker,
                            "assignment_certainty": "EXPLICIT",
                            "citations": [{"segment_refs": [ref], "quote": text[:120]}]})
    if segs:
        topics.append({"title": "Discussion", "summary": f"Discussed {len(segs)} points.",
                       "citations": [{"segment_refs": [first_ref]}]})
    summary = "Synthetic meeting summary SUMMARY-MARKER."
    if canaries:
        summary += " Transcript markers: " + " ".join(canaries) + "."
    return {
        "meeting_title": "Synthetic meeting",
        "meeting_purpose": "Synthetic acceptance-test meeting.",
        "executive_summary": summary,
        "discussion_topics": topics,
        "decisions": decisions,
        "suggestions": [],
        "action_items": actions,
        "unresolved_questions": [],
        "follow_up_recommendations": [],
        "uncertainties": [],
    }


# ---------------------------------------------------------------------------------------------
# Schema fitting
# ---------------------------------------------------------------------------------------------


def _default_for(annotation: Any) -> Any:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in (Union, types.UnionType):
        if type(None) in args:
            return None
        return _default_for(args[0])
    if origin in (list, tuple, set, frozenset) or annotation in (list, tuple, set, frozenset):
        return []
    if origin is dict or annotation is dict:
        return {}
    if origin is typing.Literal:
        return args[0]
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return fit(annotation, {}, as_dict=True)
        if issubclass(annotation, Enum):
            return next(iter(annotation)).value
        if issubclass(annotation, bool):
            return False
        if issubclass(annotation, int):
            return 0
        if issubclass(annotation, float):
            return 0.0
        if issubclass(annotation, str):
            return "n/a"
        if issubclass(annotation, (date, datetime)):
            return None
    return None


def _fit_value(annotation: Any, value: Any) -> Any:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if value is None:
        return None
    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        for a in non_none:
            if isinstance(a, type) and issubclass(a, BaseModel) and isinstance(value, dict):
                return _fit_value(a, value)
        return _fit_value(non_none[0], value) if len(non_none) == 1 else value
    if origin in (list, tuple, set, frozenset) and isinstance(value, (list, tuple)):
        inner = args[0] if args else Any
        return [_fit_value(inner, v) for v in value]
    if isinstance(annotation, type) and issubclass(annotation, BaseModel) and isinstance(
            value, dict):
        return fit(annotation, value, as_dict=True)
    return value


def fit(schema: type[BaseModel], data: dict[str, Any], *, as_dict: bool = False) -> Any:
    """Fit ``data`` to ``schema`` recursively: keep known fields, synthesize required ones
    (strict structured-output schemas make every field required)."""
    out: dict[str, Any] = {}
    for name, f in schema.model_fields.items():
        key = name if name in data else (f.alias if f.alias and f.alias in data else None)
        if key is not None:
            out[name] = _fit_value(f.annotation, data[key])
        elif f.is_required():
            out[name] = _default_for(f.annotation)
    if as_dict:
        return out
    return schema.model_validate(out)


# ---------------------------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------------------------


class ScriptedProvider:
    """AIProvider test double. ``script`` items are consumed one per call; when exhausted the
    ``default`` behaviour is used. A behaviour is ``f(request, schema)`` returning a dict, a
    BaseModel, an Exception instance (raised) or an awaitable of those."""

    def __init__(self, script: list[Behavior] | None = None, *,
                 default: Behavior = grounded_analysis, name: str = "scripted",
                 model: str = "scripted-v1") -> None:
        self.name = name
        self.model = model
        self.script: deque[Behavior] = deque(script or [])
        self.default = default
        self.calls: list[Any] = []  # AIRequest objects
        self.schemas: list[type[BaseModel]] = []
        self.completed = 0

    def push(self, *behaviors: Behavior) -> None:
        self.script.extend(behaviors)

    async def generate_structured(self, request: Any, schema: type[BaseModel]) -> Any:
        from app.domain.models import TokenUsage
        from app.domain.ports import AIResponse

        self.calls.append(request)
        self.schemas.append(schema)
        behavior = self.script.popleft() if self.script else self.default
        result = behavior(request, schema)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, BaseModel) and isinstance(result, schema):
            parsed = result
        else:
            data = result.model_dump(mode="json") if isinstance(result, BaseModel) else result
            parsed = fit(schema, data)
        self.completed += 1
        usage = TokenUsage(input_tokens=self.count_tokens(request.user_content)
                           + self.count_tokens(request.system_prompt),
                           output_tokens=256, estimated_cost_usd=0.0025)
        return AIResponse[schema](parsed=parsed, usage=usage, model=self.model,  # type: ignore[valid-type]
                                  raw_finish_reason="stop")

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    # -- helpers for assertions --------------------------------------------------------------
    @property
    def call_count(self) -> int:
        return len(self.calls)

    def contents(self) -> list[str]:
        return [c.user_content for c in self.calls]


# ---------------------------------------------------------------------------------------------
# Ready-made behaviours
# ---------------------------------------------------------------------------------------------


def raise_(exc_factory: Callable[[], BaseException]) -> Behavior:
    return lambda request, schema: exc_factory()


def hang(seconds: float) -> Behavior:
    async def _b(request: Any, schema: type[BaseModel]) -> Any:
        await asyncio.sleep(seconds)
        return grounded_analysis(request, schema)

    return _b


def with_overrides(**changes: Any) -> Behavior:
    def _b(request: Any, schema: type[BaseModel]) -> dict[str, Any]:
        d = grounded_analysis(request, schema)
        d.update(changes)
        return d

    return _b


def then(fn: Callable[[dict[str, Any], Any], dict[str, Any]]) -> Behavior:
    def _b(request: Any, schema: type[BaseModel]) -> dict[str, Any]:
        return fn(grounded_analysis(request, schema), request)

    return _b


AwaitableBehavior = Callable[[Any, type[BaseModel]], Awaitable[Any]]
