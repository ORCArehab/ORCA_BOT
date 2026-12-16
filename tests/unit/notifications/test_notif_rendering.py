from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pytest
from notif_fakes import (
    ATTENDEE,
    DOCS_URL,
    END,
    EXTERNAL,
    ORGANIZER,
    START,
    attendees,
    make_analysis,
)

from app.domain.models import ActionItem, Decision, DiscussionTopic
from app.notifications import sanitize
from app.notifications.rendering import (
    RecapContext,
    build_subject,
    format_meeting_date,
    render_organizer_notice,
    render_recap_chat,
    render_recap_email,
)

XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'
LINK = "Click https://evil.example.com/login and www.evil.example.com or javascript:alert(1)"


def ctx(**kw: object) -> RecapContext:
    base: dict[str, object] = {
        "meeting_instance_id": uuid.uuid4(), "title": "Weekly Clinic Ops Sync", "start": START,
        "end": END, "organizer_email": ORGANIZER, "attendees": attendees(),
        "recap_url": "https://orca-ai.internal.example.com/api/v1/meetings/x/summary",
    }
    base.update(kw)
    return RecapContext(**base)  # type: ignore[arg-type]


def test_subject_exact_format_and_timezone() -> None:
    assert build_subject("Weekly Clinic Ops Sync", START, "America/Los_Angeles") == (
        "ORCA AI | Meeting Recap — Weekly Clinic Ops Sync — Dec 16, 2026"
    )
    # 02:00 UTC Dec 17 is still Dec 16 in Los Angeles
    late = datetime(2026, 12, 17, 2, 0, tzinfo=UTC)
    assert format_meeting_date(late, "America/Los_Angeles") == "Dec 16, 2026"
    assert format_meeting_date(late, "UTC") == "Dec 17, 2026"
    assert format_meeting_date(None, "UTC") == "Date TBD"


def test_subject_strips_header_injection() -> None:
    subj = build_subject("Ops\r\nBcc: victim@example.com", START, "America/Los_Angeles")
    assert "\r" not in subj
    assert "\n" not in subj
    assert subj.startswith("ORCA AI | Meeting Recap — Ops Bcc")


def test_sections_in_order_and_footer() -> None:
    r = render_recap_email(make_analysis(), ctx(transcript_url=DOCS_URL))
    order = [r.html_body.index(f'data-section="{i}"') for i in range(1, 11)]
    assert order == sorted(order)
    titles = ["1. Meeting information", "2. Executive summary", "3. Key discussion points",
              "4. Confirmed decisions", "5. Action items", "6. Assigned individuals",
              "7. Deadlines", "8. Outstanding questions", "9. Follow-up recommendations",
              "10. Transcript"]
    pos = [r.html_body.index(t) for t in titles]
    assert pos == sorted(pos)
    text_titles = [t.split(". ", 1)[0] + ". " + t.split(". ", 1)[1].upper() for t in titles]
    tpos = [r.text_body.index(t) for t in text_titles]
    assert tpos == sorted(tpos)
    for body in (r.html_body, r.text_body):
        assert "AI-generated content" in body
        assert "review it before relying on it" in body
        assert "Confidential" in body
    assert r.subject == "ORCA AI | Meeting Recap — Weekly Clinic Ops Sync — Dec 16, 2026"


def test_transcript_section_only_when_link_given() -> None:
    without = render_recap_email(make_analysis(), ctx(transcript_url=None))
    assert 'data-section="10"' not in without.html_body
    assert "docs.google.com" not in without.html_body + without.text_body
    with_link = render_recap_email(make_analysis(), ctx(transcript_url=DOCS_URL))
    assert f'href="{DOCS_URL}"' in with_link.html_body


def test_ai_output_is_escaped_and_defanged() -> None:
    analysis = make_analysis(
        executive_summary=XSS + " " + LINK,
        meeting_purpose='"><a href="https://evil.example.com">x</a>',
        discussion_topics=(DiscussionTopic(title=XSS, summary=LINK),),
        decisions=(Decision(description=XSS),),
        action_items=(ActionItem(description=XSS, assignee_name="<b>Eve</b>"),),
        unresolved_questions=(LINK,),
        follow_up_recommendations=("‮evil bidi override",),
    )
    r = render_recap_email(analysis, ctx())
    html = r.html_body
    assert "<script" not in html
    assert "<img" not in html
    assert "&lt;script&gt;" in html
    assert "<b>Eve</b>" not in html
    # the only hrefs are application-built links
    hrefs = re.findall(r'href="([^"]+)"', html)
    assert hrefs == ["https://orca-ai.internal.example.com/api/v1/meetings/x/summary"]
    assert "https://evil" not in html
    assert "https://evil" not in r.text_body
    assert "https[:]//evil.example.com" in r.text_body
    assert "www[.]evil" in r.text_body
    assert "javascript[:]" in r.text_body
    assert "‮" not in html
    assert "‮" not in r.text_body


def test_length_limits_applied() -> None:
    long = "x" * 3999
    analysis = make_analysis(executive_summary=long,
                             unresolved_questions=tuple(f"q{i}" for i in range(200)))
    r = render_recap_email(analysis, ctx())
    assert r.text_body.count("\n- q") == sanitize.LIMIT_LIST_ITEMS
    assert sanitize.clean_text("y" * 5000, 100).endswith("…")
    assert len(sanitize.clean_text("y" * 5000, 100)) == 100


def test_ai_assignee_email_is_display_only_and_attendees_listed() -> None:
    r = render_recap_email(make_analysis(), ctx())
    assert ATTENDEE in r.text_body  # shown as owner text
    assert EXTERNAL in r.text_body  # attendee list is trusted calendar data, shown as text
    assert "orcabot@" not in r.text_body.split("2. EXECUTIVE")[0].split("Invited:")[1]


def test_chat_render_short_and_neutralised() -> None:
    analysis = make_analysis(executive_summary="Hi <users/all> see <https://evil.example|here>",
                             decisions=(Decision(description="<b>bold</b> decision"),))
    c = render_recap_chat(analysis, ctx(transcript_url=DOCS_URL), card_id="recap-1")
    assert "<users/all>" not in c.text
    assert "<https" not in c.text
    assert "docs.google.com" not in c.text
    assert "docs.google.com" not in str(c.cards_v2)
    assert "Action items: 2" in c.text
    card = c.cards_v2[0]
    assert card["cardId"] == "recap-1"
    widgets = card["card"]["sections"][0]["widgets"]
    assert "&lt;b&gt;bold&lt;/b&gt;" in str(widgets)
    assert "<b>bold</b>" not in str(widgets)
    buttons = [w for w in widgets if "buttonList" in w]
    assert buttons[0]["buttonList"]["buttons"][0]["onClick"]["openLink"]["url"].startswith(
        "https://orca-ai.internal.example.com/")


@pytest.mark.parametrize("kind", ["NO_TRANSCRIPT", "TRANSCRIPT_ACCESS_DENIED",
                                  "PROCESSING_FAILED"])
def test_organizer_notices_render(kind: str) -> None:
    r = render_organizer_notice(kind, ctx(title="<i>Ops</i>"))
    assert "<i>Ops</i>" not in r.html_body
    assert "&lt;i&gt;Ops&lt;/i&gt;" in r.html_body
    assert "Dec 16, 2026" in r.subject
    if kind == "NO_TRANSCRIPT":
        assert "Transcription must be turned on" in r.text_body
        assert "Start transcription" in r.text_body


def test_unknown_notice_rejected() -> None:
    with pytest.raises(ValueError, match="unknown notice"):
        render_organizer_notice("SOMETHING", ctx())
