"""Deterministic post-processing guards applied to every model output.

These guards are the core safety logic of the AI layer and do NOT depend on model behavior:

* citations referencing unknown segment refs are removed; quotes not found verbatim in the
  cited segments are removed;
* decisions / action items without at least one valid citation are dropped;
* decisions / action items supported ONLY by segments flagged as prompt injection are dropped;
* ``assignee_name`` must appear in the transcript (speaker list or segment text), else it is
  nulled and certainty set to UNCERTAIN;
* ``assignee_email`` is ALWAYS computed here (never taken from the model) by exact / unique
  name match against ``MeetingContext.attendees``;
* ``due_date`` is kept only if a cited segment contains an explicit date expression for that
  date; otherwise it is nulled and ``due_date_text`` keeps the deadline wording actually found
  in the cited segments (e.g. "by Friday"), if any;
* near-duplicate action items / decisions are merged (citations unioned);
* all text is length-clamped, stripped of control characters and e-mail addresses;
* ``meeting_title`` is always the trusted calendar title, never model output.

Warnings are content-free: codes, counts and segment refs only.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

from app.domain.enums import Certainty
from app.domain.models import (
    ActionItem,
    Decision,
    DiscussionTopic,
    MeetingAnalysis,
    MeetingContext,
    Transcript,
    TranscriptCitation,
    TranscriptSegment,
)
from app.intelligence.injection import (
    PROMPT_INJECTION_WARNING,
    InjectionFlag,
    injection_uncertainty,
)
from app.intelligence.schemas.analysis import (
    ActionItemOut,
    CitationOut,
    DecisionOut,
    MeetingAnalysisOutput,
    TopicOut,
)

MAX_TOPICS = 20
MAX_DECISIONS = 50
MAX_ACTION_ITEMS = 50
MAX_LIST_STRINGS = 20
MAX_LIST_STRING_LEN = 500
MAX_REFS_PER_CITATION = 20
DEDUPE_THRESHOLD = 0.8

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS = re.compile(r"\s+")
_NON_WORD = re.compile(r"[^\w\s]")
_STOPWORDS = frozenset({
    "a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "by", "with", "will", "be",
    "is", "are", "should", "needs", "need", "please",
})

_MONTHS = {
    name: i for i, names in enumerate(
        [("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"),
         ("may",), ("june", "jun"), ("july", "jul"), ("august", "aug"),
         ("september", "sep", "sept"), ("october", "oct"), ("november", "nov"),
         ("december", "dec")], start=1) for name in names
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.I
)
_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+({_MONTH_RE})\.?(?:,?\s+(\d{{4}}))?\b", re.I
)
_US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_WEEKDAYS = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_RELATIVE = re.compile(
    rf"\b(?:(?:by|before|until|no later than|due|on|this|next)\s+(?:the\s+)?"
    rf"(?:end of (?:the\s+)?(?:day|week|month|quarter|year)|eod|eow|tomorrow|"
    rf"(?:next|this)\s+(?:week|month|quarter)|next\s+{_WEEKDAYS}|{_WEEKDAYS}|week|month)"
    rf"|end of (?:the\s+)?(?:day|week|month|quarter|year)|tomorrow|next (?:week|month)"
    rf"|in \d+ (?:days?|weeks?))\b",
    re.I,
)
_CERTAINTY_RANK = {Certainty.UNCERTAIN: 0, Certainty.INFERRED: 1, Certainty.EXPLICIT: 2}


# ------------------------------------------------------------------------------------------
# text helpers
# ------------------------------------------------------------------------------------------


def _clean(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    text = _CONTROL.sub(" ", text)
    text = _EMAIL.sub("[email removed]", text)
    text = _WS.sub(" ", text).strip()
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _NON_WORD.sub(" ", text)
    return _WS.sub(" ", text).strip()


def _norm_tokens(text: str) -> list[str]:
    return [t for t in _norm(text).split() if t not in _STOPWORDS]


def similarity(a: str, b: str) -> float:
    """Normalized text similarity in [0, 1]: min of sequence ratio and token Jaccard.

    Using the *minimum* keeps distinct tasks that differ in one meaningful word (a name, a
    document) apart, while identical/near-identical restatements still score high.
    """
    ta, tb = _norm_tokens(a), _norm_tokens(b)
    if not ta or not tb:
        return 0.0
    if ta == tb:
        return 1.0
    seq = SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    sa, sb = set(ta), set(tb)
    jac = len(sa & sb) / len(sa | sb)
    return min(seq, jac)


def is_near_duplicate(a: str, b: str, threshold: float = 0.8) -> bool:
    """Near-duplicate iff numbers mentioned are identical and similarity >= threshold."""
    nums_a = {t for t in _norm_tokens(a) if any(ch.isdigit() for ch in t)}
    nums_b = {t for t in _norm_tokens(b) if any(ch.isdigit() for ch in t)}
    if nums_a != nums_b:
        return False
    return similarity(a, b) >= threshold


# ------------------------------------------------------------------------------------------
# date helpers
# ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DateExpr:
    year: int | None
    month: int
    day: int

    def supports(self, d: date) -> bool:
        return self.month == d.month and self.day == d.day and self.year in (None, d.year)


def explicit_dates(text: str) -> list[_DateExpr]:
    found: list[_DateExpr] = []

    def add(y: str | None, m: int, d: str) -> None:
        day = int(d)
        year = int(y) if y else None
        if year is not None and year < 100:
            year += 2000
        if 1 <= m <= 12 and 1 <= day <= 31:
            found.append(_DateExpr(year, m, day))

    for y, m, d in _ISO_DATE.findall(text):
        add(y, int(m), d)
    for mon, d, y in _MONTH_DAY.findall(text):
        add(y or None, _MONTHS[mon.casefold()], d)
    for d, mon, y in _DAY_MONTH.findall(text):
        add(y or None, _MONTHS[mon.casefold()], d)
    for m, d, y in _US_DATE.findall(text):
        add(y or None, int(m), d)
    return found


def deadline_phrases(text: str) -> list[str]:
    phrases = [m.group(0) for m in _RELATIVE.finditer(text)]
    phrases += [m.group(0) for m in _MONTH_DAY.finditer(text)]
    phrases += [m.group(0) for m in _ISO_DATE.finditer(text)]
    return phrases


def _parse_iso(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------
# guard implementation
# ------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Ctx:
    segments: dict[str, TranscriptSegment]
    speakers: list[str]
    all_text_norm: str
    strong_refs: frozenset[str]
    attendees: list[tuple[str, str]]  # (normalized name, email)
    counters: Counter[str] = field(default_factory=Counter)
    flagged_drop_refs: set[str] = field(default_factory=set)


def _build_ctx(
    transcript: Transcript, context: MeetingContext, flags: Sequence[InjectionFlag],
    bot_email: str | None,
) -> _Ctx:
    segments = {s.ref: s for s in transcript.segments}
    speakers = sorted({s.speaker for s in transcript.segments if s.speaker})
    attendees: list[tuple[str, str]] = []
    for a in context.attendees:
        if a.is_self or a.resource:
            continue
        if bot_email and a.email.casefold() == bot_email.casefold():
            continue
        name = a.display_name or re.sub(r"[._-]+", " ", a.email.split("@", 1)[0])
        if _norm(name):
            attendees.append((_norm(name), a.email))
    return _Ctx(
        segments=segments,
        speakers=speakers,
        all_text_norm=" " + " ".join(_norm(s.text) for s in transcript.segments) + " ",
        strong_refs=frozenset(f.ref for f in flags if f.strong),
        attendees=attendees,
    )


def _clean_citations(cits: Iterable[CitationOut], ctx: _Ctx) -> list[TranscriptCitation]:
    out: list[TranscriptCitation] = []
    for c in cits:
        refs: list[str] = []
        for raw in c.segment_refs:
            ref = raw.strip().strip("[]")
            if ref in ctx.segments:
                if ref not in refs:
                    refs.append(ref)
            else:
                ctx.counters["citation_ref_invalid"] += 1
        refs = refs[:MAX_REFS_PER_CITATION]
        if not refs:
            continue
        quote = _clean(c.quote, 400)
        if quote is not None:
            haystack = " ".join(_norm(ctx.segments[r].text) for r in refs)
            if _norm(quote.rstrip("…")) not in haystack:
                ctx.counters["quote_unverified_removed"] += 1
                quote = None
        out.append(TranscriptCitation(segment_refs=tuple(refs), quote=quote))
    return out


def _refs(cits: Sequence[TranscriptCitation]) -> set[str]:
    return {r for c in cits for r in c.segment_refs}


def _only_injection(cits: Sequence[TranscriptCitation], ctx: _Ctx) -> bool:
    refs = _refs(cits)
    return bool(refs) and refs <= ctx.strong_refs


def _name_in_transcript(name: str, ctx: _Ctx, cited: Iterable[str] | None = None) -> bool:
    n = _norm(name)
    if not n:
        return False
    tokens = n.split()
    for sp in ctx.speakers:
        sn = _norm(sp)
        st = sn.split()
        if n == sn or (len(tokens) == 1 and st and tokens[0] == st[0]) or (
            set(tokens) <= set(st)
        ):
            if cited is None:
                return True
            # Restricted to cited segments: speaker must have spoken one of them.
            if any(_norm(ctx.segments[r].speaker or "") == sn for r in cited):
                return True
    haystack = (
        ctx.all_text_norm if cited is None
        else " " + " ".join(_norm(ctx.segments[r].text) for r in cited) + " "
    )
    return f" {n} " in haystack


def resolve_assignee_email(name: str | None, ctx_attendees: Sequence[tuple[str, str]]
                           ) -> str | None:
    """Exact (normalized) full-name match, else unique first-name match. Never guesses."""
    if not name:
        return None
    n = _norm(name)
    exact = {email for an, email in ctx_attendees if an == n}
    if len(exact) == 1:
        return exact.pop()
    if exact:
        return None  # ambiguous
    tokens = n.split()
    if len(tokens) == 1:
        first = {email for an, email in ctx_attendees if an.split()[:1] == tokens}
        if len(first) == 1:
            return first.pop()
    return None


def _guard_action(item: ActionItemOut, ctx: _Ctx) -> ActionItem | None:
    description = _clean(item.description, 1000)
    if description is None:
        ctx.counters["action_item_dropped_empty"] += 1
        return None
    citations = _clean_citations(item.citations, ctx)
    if not citations:
        ctx.counters["action_item_dropped_no_citation"] += 1
        return None
    if _only_injection(citations, ctx):
        ctx.counters["action_item_dropped_injection_only"] += 1
        ctx.flagged_drop_refs |= _refs(citations)
        return None
    cited = sorted(_refs(citations))
    cited_text = " ".join(ctx.segments[r].text for r in cited)

    # --- assignee -----------------------------------------------------------------------
    assignee = _clean(item.assignee_name, 200)
    certainty = Certainty(item.assignment_certainty)
    if assignee is not None and not _name_in_transcript(assignee, ctx):
        ctx.counters["assignee_unverified_removed"] += 1
        assignee = None
    if assignee is None:
        certainty = Certainty.UNCERTAIN
    elif certainty == Certainty.EXPLICIT and not _name_in_transcript(assignee, ctx, cited):
        ctx.counters["assignee_certainty_downgraded"] += 1
        certainty = Certainty.INFERRED
    email = resolve_assignee_email(assignee, ctx.attendees)

    # --- due date -----------------------------------------------------------------------
    due = _parse_iso(item.due_date)
    if item.due_date and due is None:
        ctx.counters["due_date_invalid_removed"] += 1
    if due is not None and not any(e.supports(due) for e in explicit_dates(cited_text)):
        ctx.counters["due_date_unsupported_removed"] += 1
        due = None
    phrases = deadline_phrases(cited_text)
    due_text = _clean(item.due_date_text, 200)
    if due_text is not None and _norm(due_text) not in _norm(cited_text):
        due_text = _clean(phrases[0], 200) if phrases else None
        if due_text is None:
            ctx.counters["due_date_text_unsupported_removed"] += 1
    elif due_text is None and due is None and item.due_date and phrases:
        due_text = _clean(phrases[0], 200)

    return ActionItem(
        description=description,
        assignee_name=assignee,
        assignee_email=email,
        due_date=due,
        due_date_text=due_text,
        assignment_certainty=certainty,
        citations=tuple(citations),
    )


def _guard_decision(item: DecisionOut, ctx: _Ctx) -> Decision | None:
    description = _clean(item.description, 1000)
    if description is None:
        ctx.counters["decision_dropped_empty"] += 1
        return None
    citations = _clean_citations(item.citations, ctx)
    if not citations:
        ctx.counters["decision_dropped_no_citation"] += 1
        return None
    if _only_injection(citations, ctx):
        ctx.counters["decision_dropped_injection_only"] += 1
        ctx.flagged_drop_refs |= _refs(citations)
        return None
    return Decision(
        description=description, certainty=Certainty(item.certainty), citations=tuple(citations)
    )


def _guard_topic(item: TopicOut, ctx: _Ctx) -> DiscussionTopic | None:
    title = _clean(item.title, 200)
    summary = _clean(item.summary, 2000)
    if title is None or summary is None:
        return None
    return DiscussionTopic(
        title=title, summary=summary, citations=tuple(_clean_citations(item.citations, ctx))
    )


def _merge_citations(a: Sequence[TranscriptCitation], b: Sequence[TranscriptCitation]
                     ) -> tuple[TranscriptCitation, ...]:
    seen = {c.segment_refs for c in a}
    merged = list(a)
    for c in b:
        if c.segment_refs not in seen:
            merged.append(c)
            seen.add(c.segment_refs)
    return tuple(merged)


def dedupe_action_items(items: Sequence[ActionItem]) -> tuple[list[ActionItem], int]:
    result: list[ActionItem] = []
    merged_count = 0
    for item in items:
        for i, existing in enumerate(result):
            compatible = (
                existing.assignee_name is None or item.assignee_name is None
                or _norm(existing.assignee_name) == _norm(item.assignee_name)
            )
            if compatible and is_near_duplicate(
                existing.description, item.description, DEDUPE_THRESHOLD
            ):
                stronger = (
                    _CERTAINTY_RANK[item.assignment_certainty]
                    > _CERTAINTY_RANK[existing.assignment_certainty]
                )
                use_item_assignee = existing.assignee_name is None or (
                    stronger and item.assignee_name is not None
                )
                result[i] = existing.model_copy(update={
                    "assignee_name": item.assignee_name if use_item_assignee
                    else existing.assignee_name,
                    "assignee_email": item.assignee_email if use_item_assignee
                    else existing.assignee_email,
                    "assignment_certainty": item.assignment_certainty if use_item_assignee
                    else existing.assignment_certainty,
                    "due_date": existing.due_date or item.due_date,
                    "due_date_text": existing.due_date_text or item.due_date_text,
                    "citations": _merge_citations(existing.citations, item.citations),
                })
                merged_count += 1
                break
        else:
            result.append(item)
    return result, merged_count


def dedupe_decisions(items: Sequence[Decision]) -> tuple[list[Decision], int]:
    result: list[Decision] = []
    merged_count = 0
    for item in items:
        for i, existing in enumerate(result):
            if is_near_duplicate(existing.description, item.description, DEDUPE_THRESHOLD):
                certainty = max(existing.certainty, item.certainty,
                                key=lambda c: _CERTAINTY_RANK[c])
                result[i] = existing.model_copy(update={
                    "certainty": certainty,
                    "citations": _merge_citations(existing.citations, item.citations),
                })
                merged_count += 1
                break
        else:
            result.append(item)
    return result, merged_count


def _clean_strings(values: Iterable[str], limit: int = MAX_LIST_STRINGS) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        c = _clean(v, MAX_LIST_STRING_LEN)
        if c is None or _norm(c) in seen:
            continue
        seen.add(_norm(c))
        out.append(c)
    return tuple(out[:limit])


def apply_guards(
    output: MeetingAnalysisOutput,
    transcript: Transcript,
    context: MeetingContext,
    *,
    injection_flags: Sequence[InjectionFlag] = (),
    bot_email: str | None = None,
) -> tuple[MeetingAnalysis, list[str]]:
    """Validate/repair a model output into a trusted :class:`MeetingAnalysis`.

    Returns ``(analysis, warnings)``; warnings contain only codes, counts and segment refs.
    """
    ctx = _build_ctx(transcript, context, injection_flags, bot_email)

    decisions = [d for d in (_guard_decision(x, ctx) for x in output.decisions) if d]
    decisions, dec_merged = dedupe_decisions(decisions)
    actions = [a for a in (_guard_action(x, ctx) for x in output.action_items) if a]
    actions, act_merged = dedupe_action_items(actions)
    topics = [t for t in (_guard_topic(x, ctx) for x in output.discussion_topics) if t]
    if dec_merged:
        ctx.counters["decisions_deduplicated"] += dec_merged
    if act_merged:
        ctx.counters["action_items_deduplicated"] += act_merged
    for name, values, cap in (("decisions", decisions, MAX_DECISIONS),
                              ("action_items", actions, MAX_ACTION_ITEMS),
                              ("topics", topics, MAX_TOPICS)):
        if len(values) > cap:
            ctx.counters[f"{name}_truncated"] += len(values) - cap

    uncertainties = list(output.uncertainties)
    note = injection_uncertainty(injection_flags)
    if note:
        uncertainties.insert(0, note)
    dropped_unsupported = (
        ctx.counters["decision_dropped_no_citation"]
        + ctx.counters["action_item_dropped_no_citation"]
    )
    if dropped_unsupported:
        uncertainties.append(
            f"{dropped_unsupported} proposed decision(s)/action item(s) without transcript "
            "support were removed."
        )
    if ctx.counters["assignee_unverified_removed"]:
        uncertainties.append(
            "Some action item owners could not be verified against the transcript and were "
            "left unassigned."
        )

    analysis = MeetingAnalysis(
        meeting_title=_clean(context.title, 300) or "Meeting",
        meeting_purpose=_clean(output.meeting_purpose, 1000),
        executive_summary=_clean(output.executive_summary, 4000) or "No summary available.",
        discussion_topics=tuple(topics[:MAX_TOPICS]),
        decisions=tuple(decisions[:MAX_DECISIONS]),
        suggestions=_clean_strings(output.suggestions),
        action_items=tuple(actions[:MAX_ACTION_ITEMS]),
        unresolved_questions=_clean_strings(output.unresolved_questions),
        follow_up_recommendations=_clean_strings(output.follow_up_recommendations),
        uncertainties=_clean_strings(uncertainties),
    )

    warnings = [f"guard:{code}:{n}" for code, n in sorted(ctx.counters.items()) if n]
    strong = [f.ref for f in injection_flags if f.strong]
    weak = [f.ref for f in injection_flags if not f.strong]
    if strong:
        warnings.insert(0, PROMPT_INJECTION_WARNING)
        warnings.append(f"injection:flagged_segments:{len(strong)} refs={','.join(strong[:20])}")
    if weak:
        warnings.append(f"injection:distribution_language:{len(weak)} refs={','.join(weak[:20])}")
    return analysis, warnings
