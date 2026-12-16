"""Rendering of meeting recaps and organizer notices (email HTML + plain text, Chat card).

Two kinds of input are kept strictly apart:

* **Trusted** facts (:class:`RecapContext`): meeting title / times / organizer / attendees from
  the calendar, application-built links (portal, authorised transcript link).
* **Untrusted** AI output (:class:`~app.domain.models.MeetingAnalysis`): every string is passed
  through :mod:`app.notifications.sanitize` (control chars stripped, length-limited, URLs
  defanged) and then HTML-escaped by Jinja2 autoescape. AI output can never introduce links,
  markup, recipients or headers.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.domain.enums import Certainty
from app.domain.models import CalendarAttendee, MeetingAnalysis
from app.notifications import sanitize as s

TEMPLATE_DIR = Path(__file__).parent / "templates"

# --- Branding (PLACEHOLDER) ------------------------------------------------------------------
# Neutral placeholder palette. REPLACE with ORCA Rehab approved brand assets (colours, logo URL
# hosted on an approved domain) before the pilot. No remote images are loaded by default.
BRAND: dict[str, str] = {
    "name": "ORCA AI",
    "org_name": "ORCA Rehab",
    "primary": "#1F4E79",  # PLACEHOLDER — replace with approved primary colour
    "accent": "#2E86AB",  # PLACEHOLDER — replace with approved accent colour
    "muted": "#5F6B7A",
    "background": "#F4F6F8",
    "logo_url": "",  # PLACEHOLDER — approved, internally hosted HTTPS logo URL (optional)
}

SUBJECT_TEMPLATE = "ORCA AI | Meeting Recap — {title} — {date}"
SUBJECT_TITLE_LIMIT = 150

NOTICE_KINDS = ("NO_TRANSCRIPT", "TRANSCRIPT_ACCESS_DENIED", "PROCESSING_FAILED")

_env: Environment | None = None


def template_env() -> Environment:
    global _env  # immutable, lazily-built template cache (no request state)
    if _env is None:
        _env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            # Autoescape ON for every HTML template (and default for strings rendered as html).
            autoescape=select_autoescape(enabled_extensions=("html", "html.j2"),
                                         default_for_string=True, default=True),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=True,
        )
    return _env


def _text_env() -> Environment:
    """Plain-text templates: no HTML escaping (content is already sanitised), still strict."""
    return Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=False,  # noqa: S701 — text/plain output; values pre-sanitised, never HTML
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


# --------------------------------------------------------------------------------------------
# Trusted context
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RecapContext:
    """Application-derived (trusted) facts. Never populated from AI output."""

    meeting_instance_id: UUID
    title: str
    start: datetime | None
    end: datetime | None
    organizer_email: str
    attendees: tuple[CalendarAttendee, ...] = ()
    timezone: str = "America/Los_Angeles"
    recap_url: str | None = None  # internal portal / API link to the full recap
    transcript_url: str | None = None  # only set when the recipient may view the transcript


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def format_meeting_date(start: datetime | None, timezone: str) -> str:
    """``Dec 16, 2026`` in the meeting's timezone (``Date TBD`` when unknown)."""
    if start is None:
        return "Date TBD"
    local = start.astimezone(_zone(timezone))
    return f"{local:%b} {local.day}, {local.year}"


def _format_time_range(start: datetime | None, end: datetime | None, timezone: str) -> str:
    if start is None:
        return "Time not available"
    tz = _zone(timezone)
    ls = start.astimezone(tz)

    def hm(d: datetime) -> str:
        return f"{d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"

    out = f"{format_meeting_date(start, timezone)}, {hm(ls)}"
    if end is not None:
        out += f" – {hm(end.astimezone(tz))}"
    return f"{out} ({ls.tzname() or timezone})"


def build_subject(title: str, start: datetime | None, timezone: str) -> str:
    clean_title = s.header_safe(title or "Untitled meeting", SUBJECT_TITLE_LIMIT) or (
        "Untitled meeting"
    )
    return SUBJECT_TEMPLATE.format(title=clean_title, date=format_meeting_date(start, timezone))


def _safe_link(url: str | None) -> str | None:
    """Application-built links must be absolute http(s) URLs without whitespace/quotes."""
    if not url:
        return None
    if not (url.startswith("https://") or url.startswith("http://")):
        return None
    if any(c in url for c in " \t\r\n\"'<>`"):
        return None
    return url


# --------------------------------------------------------------------------------------------
# View model
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActionItemView:
    description: str
    owner: str
    due: str
    flagged: bool  # assignment or due date not explicit -> "verify"


@dataclass(frozen=True, slots=True)
class DecisionView:
    description: str
    inferred: bool


@dataclass(frozen=True, slots=True)
class TopicView:
    title: str
    summary: str


@dataclass(frozen=True, slots=True)
class RecapView:
    brand: dict[str, str]
    subject: str
    title: str
    when: str
    organizer: str
    attendees: list[str]
    attendee_overflow: int
    purpose: str
    executive_summary: str
    topics: list[TopicView]
    decisions: list[DecisionView]
    suggestions: list[str]
    action_items: list[ActionItemView]
    assignees: list[str]
    deadlines: list[ActionItemView]
    questions: list[str]
    follow_ups: list[str]
    recap_url: str | None
    transcript_url: str | None
    extra: dict[str, Any] = field(default_factory=dict)


_MAX_ATTENDEES_SHOWN = 25


def _format_due(due: date | None, due_text: str | None) -> str:
    if due is not None:
        return f"{due:%b} {due.day}, {due.year}"
    return s.clean_text(due_text, 120) if due_text else ""


def build_recap_view(analysis: MeetingAnalysis, ctx: RecapContext) -> RecapView:
    attendees = [
        f"{s.header_safe(a.display_name, 80)} <{a.email}>" if a.display_name else a.email
        for a in ctx.attendees
        if not a.resource and not a.is_self
    ]
    topics = [
        TopicView(s.clean_text(t.title, s.LIMIT_TITLE),
                  s.clean_text(t.summary, 2000, multiline=True))
        for t in analysis.discussion_topics[: s.LIMIT_LIST_ITEMS]
    ]
    decisions = [
        DecisionView(s.clean_text(d.description, s.LIMIT_ITEM),
                     inferred=d.certainty != Certainty.EXPLICIT)
        for d in analysis.decisions[: s.LIMIT_LIST_ITEMS]
        if s.clean_text(d.description)
    ]
    items: list[ActionItemView] = []
    for a in analysis.action_items[: s.LIMIT_LIST_ITEMS]:
        desc = s.clean_text(a.description, s.LIMIT_ITEM)
        if not desc:
            continue
        name = s.clean_text(a.assignee_name, 120)
        owner = name or "Unassigned"
        # assignee_email is resolved by the APPLICATION from calendar attendees (see contract);
        # it is shown as text only, never used as a recipient.
        if a.assignee_email and name:
            owner = f"{name} ({s.header_safe(a.assignee_email, 120)})"
        due = _format_due(a.due_date, a.due_date_text)
        flagged = a.assignment_certainty != Certainty.EXPLICIT
        items.append(ActionItemView(desc, owner, due, flagged))
    assignees: list[str] = []
    for it in items:
        if it.owner != "Unassigned" and it.owner not in assignees:
            assignees.append(it.owner)
    return RecapView(
        brand=BRAND,
        subject=build_subject(ctx.title, ctx.start, ctx.timezone),
        title=s.header_safe(ctx.title or "Untitled meeting", s.LIMIT_TITLE),
        when=_format_time_range(ctx.start, ctx.end, ctx.timezone),
        organizer=s.header_safe(ctx.organizer_email, 320),
        attendees=attendees[:_MAX_ATTENDEES_SHOWN],
        attendee_overflow=max(len(attendees) - _MAX_ATTENDEES_SHOWN, 0),
        purpose=s.clean_text(analysis.meeting_purpose, s.LIMIT_ITEM),
        executive_summary=s.clean_text(analysis.executive_summary, s.LIMIT_PARAGRAPH,
                                       multiline=True),
        topics=topics,
        decisions=decisions,
        suggestions=s.clean_list(analysis.suggestions),
        action_items=items,
        assignees=assignees,
        deadlines=[i for i in items if i.due],
        questions=s.clean_list(analysis.unresolved_questions)
        + [f"(Uncertain) {u}" for u in s.clean_list(analysis.uncertainties)],
        follow_ups=s.clean_list(analysis.follow_up_recommendations),
        recap_url=_safe_link(ctx.recap_url),
        transcript_url=_safe_link(ctx.transcript_url),
    )


# --------------------------------------------------------------------------------------------
# Outputs
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderedEmail:
    subject: str
    html_body: str
    text_body: str


@dataclass(frozen=True, slots=True)
class RenderedChat:
    text: str
    cards_v2: tuple[dict[str, Any], ...]


def render_recap_email(analysis: MeetingAnalysis, ctx: RecapContext) -> RenderedEmail:
    view = build_recap_view(analysis, ctx)
    html_body = template_env().get_template("recap_email.html.j2").render(v=view)
    text_body = _text_env().get_template("recap_email.txt.j2").render(v=view)
    return RenderedEmail(subject=view.subject, html_body=html_body, text_body=text_body)


_CHAT_SUMMARY_LIMIT = 1200
_CHAT_DECISIONS_SHOWN = 5


def render_recap_chat(analysis: MeetingAnalysis, ctx: RecapContext, *, card_id: str
                      ) -> RenderedChat:
    """Short Chat summary: executive summary + decisions + action-item count + recap link.
    Never includes the transcript link (a space is not a per-person audience)."""
    view = build_recap_view(analysis, ctx)
    summary = s.truncate(view.executive_summary.replace("\n", " "), _CHAT_SUMMARY_LIMIT)
    decisions = view.decisions[:_CHAT_DECISIONS_SHOWN]
    lines = [
        f"*ORCA AI | Meeting Recap — {s.chat_text_safe(view.title, s.LIMIT_TITLE)}*",
        s.chat_text_safe(view.when, 200),
        "",
        s.chat_text_safe(summary, _CHAT_SUMMARY_LIMIT + 10),
    ]
    if decisions:
        lines += ["", "*Confirmed decisions*"]
        lines += [f"• {s.chat_text_safe(d.description)}" + (" (inferred — verify)"
                                                          if d.inferred else "")
                  for d in decisions]
    lines += ["", f"Action items: {len(view.action_items)}"]
    if view.recap_url:
        lines.append(f"Full recap: {view.recap_url}")
    lines += ["", "_AI-generated content — review before relying on it. Confidential._"]
    text = "\n".join(lines)

    e = html.escape
    widgets: list[dict[str, Any]] = [
        {"textParagraph": {"text": e(summary) or "<i>No summary available.</i>"}},
    ]
    if decisions:
        dec_html = "<br>".join(
            f"• {e(d.description)}" + (" <i>(inferred — verify)</i>" if d.inferred else "")
            for d in decisions
        )
        widgets.append({"decoratedText": {"topLabel": "Confirmed decisions",
                                          "text": dec_html, "wrapText": True}})
    widgets.append({"decoratedText": {"topLabel": "Action items",
                                      "text": str(len(view.action_items))}})
    if view.recap_url:
        widgets.append({"buttonList": {"buttons": [
            {"text": "Open full recap", "onClick": {"openLink": {"url": view.recap_url}}}
        ]}})
    widgets.append({"textParagraph": {"text": "<i>AI-generated content — review before "
                                              "relying on it. Confidential: intended only "
                                              "for authorized meeting participants.</i>"}})
    card = {
        "cardId": card_id,
        "card": {
            "header": {"title": "ORCA AI | Meeting Recap",
                       "subtitle": s.truncate(f"{view.title} — "
                                              f"{format_meeting_date(ctx.start, ctx.timezone)}",
                                              200)},
            "sections": [{"widgets": widgets}],
        },
    }
    return RenderedChat(text=text, cards_v2=(card,))


# --------------------------------------------------------------------------------------------
# Organizer notices
# --------------------------------------------------------------------------------------------

_NOTICE_SUBJECTS = {
    "NO_TRANSCRIPT": "ORCA AI | No transcript available — {title} — {date}",
    "TRANSCRIPT_ACCESS_DENIED": "ORCA AI | Transcript not accessible — {title} — {date}",
    "PROCESSING_FAILED": "ORCA AI | Meeting recap could not be produced — {title} — {date}",
}


def render_organizer_notice(kind: str, ctx: RecapContext) -> RenderedEmail:
    if kind not in _NOTICE_SUBJECTS:
        raise ValueError(f"unknown notice kind {kind!r}")
    title = s.header_safe(ctx.title or "Untitled meeting", SUBJECT_TITLE_LIMIT)
    subject = _NOTICE_SUBJECTS[kind].format(
        title=title, date=format_meeting_date(ctx.start, ctx.timezone)
    )
    data = {
        "brand": BRAND,
        "kind": kind,
        "title": title,
        "when": _format_time_range(ctx.start, ctx.end, ctx.timezone),
        "subject": subject,
    }
    html_body = template_env().get_template("organizer_notice.html.j2").render(**data)
    text_body = _text_env().get_template("organizer_notice.txt.j2").render(**data)
    return RenderedEmail(subject=subject, html_body=html_body, text_body=text_body)
