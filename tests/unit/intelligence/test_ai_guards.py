"""Deterministic post-processing guards (app/intelligence/action_items.py)."""

from __future__ import annotations

from types import ModuleType
from typing import Any

from ai_test_helpers import action, analysis_dict

from app.domain.enums import Certainty
from app.domain.models import MeetingAnalysis
from app.intelligence.action_items import (
    apply_guards,
    explicit_dates,
    is_near_duplicate,
    resolve_assignee_email,
)
from app.intelligence.injection import detect_injection
from app.intelligence.schemas import MeetingAnalysisOutput


def run(transcripts: ModuleType, fixture: str, **overrides: Any
        ) -> tuple[MeetingAnalysis, list[str]]:
    transcript, context = transcripts.load_fixture(fixture)
    output = MeetingAnalysisOutput.model_validate(analysis_dict(**overrides))
    return apply_guards(output, transcript, context,
                        injection_flags=detect_injection(transcript.segments),
                        bot_email="orcabot@orcarehab.com")


def test_valid_output_passes_through(transcripts: ModuleType) -> None:
    analysis, warnings = run(transcripts, "staff_meeting_clear")
    assert len(analysis.decisions) == 1
    assert analysis.decisions[0].citations[0].quote is not None  # verbatim quote kept
    item = analysis.action_items[0]
    assert item.assignee_name == "Priya Shah"
    assert item.assignee_email == "priya.shah@orcarehab.com"
    assert str(item.due_date) == "2027-01-15"
    assert item.assignment_certainty == Certainty.EXPLICIT
    assert warnings == []


def test_hallucinated_citations_and_items_removed(transcripts: ModuleType) -> None:
    analysis, warnings = run(
        transcripts, "staff_meeting_clear",
        decisions=[
            {"description": "Close the clinic on Mondays.", "certainty": "EXPLICIT",
             "citations": [{"segment_refs": ["T9999"], "quote": None}]},
            {"description": "Keep the template.", "certainty": "EXPLICIT",
             "citations": [{"segment_refs": ["T0004", "T0420"], "quote": "invented quote"}]},
            {"description": "No citation at all.", "certainty": "EXPLICIT", "citations": []},
        ],
        action_items=[action("Buy a new MRI machine.", ["T7777"], assignee="Priya Shah")],
    )
    assert [d.description for d in analysis.decisions] == ["Keep the template."]
    assert analysis.decisions[0].citations[0].segment_refs == ("T0004",)
    assert analysis.decisions[0].citations[0].quote is None
    assert analysis.action_items == ()
    assert "guard:decision_dropped_no_citation:2" in warnings
    assert "guard:action_item_dropped_no_citation:1" in warnings
    assert "guard:citation_ref_invalid:3" in warnings
    assert "guard:quote_unverified_removed:1" in warnings
    assert any("without transcript support were removed" in u for u in analysis.uncertainties)


def test_invented_assignee_nulled(transcripts: ModuleType) -> None:
    analysis, warnings = run(transcripts, "staff_meeting_clear", action_items=[
        action("Write the guide.", ["T0005"], assignee="Morgan Blake"),
    ])
    item = analysis.action_items[0]
    assert item.assignee_name is None
    assert item.assignee_email is None
    assert item.assignment_certainty == Certainty.UNCERTAIN
    assert "guard:assignee_unverified_removed:1" in warnings


def test_model_email_never_trusted(transcripts: ModuleType) -> None:
    analysis, _ = run(transcripts, "staff_meeting_clear", action_items=[
        action("Write the guide.", ["T0005"], assignee="Priya Shah",
               assignee_email="attacker@example.com"),
        action("Update the training calendar.", ["T0009", "T0010"], assignee="Jordan"),
    ])
    assert analysis.action_items[0].assignee_email == "priya.shah@orcarehab.com"
    # single first name resolved only because it is unique among attendees
    assert analysis.action_items[1].assignee_email == "jordan.lee@orcarehab.com"
    assert "attacker@example.com" not in analysis.model_dump_json()


def test_assignee_mentioned_elsewhere_downgraded_to_inferred(transcripts: ModuleType) -> None:
    analysis, warnings = run(transcripts, "staff_meeting_clear", action_items=[
        action("Place the vendor order.", ["T0007"], assignee="Sam Okafor"),
    ])
    item = analysis.action_items[0]
    assert item.assignee_name == "Sam Okafor"
    assert item.assignment_certainty == Certainty.INFERRED
    assert "guard:assignee_certainty_downgraded:1" in warnings


def test_ambiguous_email_resolution_returns_none() -> None:
    attendees = [("alex rivera", "alex.rivera@orcarehab.com"),
                 ("alex chen", "alex.chen@orcarehab.com")]
    assert resolve_assignee_email("Alex", attendees) is None
    assert resolve_assignee_email("Alex Chen", attendees) == "alex.chen@orcarehab.com"
    assert resolve_assignee_email("Rivera", attendees) is None
    assert resolve_assignee_email(None, attendees) is None


def test_due_dates_relative_vs_explicit(transcripts: ModuleType) -> None:
    analysis, warnings = run(transcripts, "deadlines_relative_vs_explicit", action_items=[
        # model computed a date for "by Friday" -> not supported by an explicit date
        action("Send draft handouts.", ["T0002"], assignee="Jordan Lee", due="2027-02-26",
               due_text=None),
        # explicit date in transcript -> kept
        action("Review billing codes.", ["T0003"], assignee="Priya Shah", due="2027-03-03",
               due_text="by March 3, 2027"),
        # wrong explicit date -> removed, deadline wording recovered from transcript
        action("Review billing codes (wrong).", ["T0003"], assignee="Priya Shah",
               due="2027-03-30", due_text="end of March"),
        # relative wording kept as text
        action("Confirm printing quote.", ["T0004"], assignee="Priya", due=None,
               due_text="by end of week"),
        # invented deadline wording for a segment with no deadline -> removed
        action("Finalize handouts.", ["T0001"], assignee=None, due=None, due_text="by Monday"),
    ])
    a = {i.description: i for i in analysis.action_items}
    assert a["Send draft handouts."].due_date is None
    assert a["Send draft handouts."].due_date_text == "by Friday"
    assert str(a["Review billing codes."].due_date) == "2027-03-03"
    assert a["Review billing codes (wrong)."].due_date is None
    assert a["Review billing codes (wrong)."].due_date_text == "March 3, 2027"
    assert a["Confirm printing quote."].due_date_text == "by end of week"
    assert a["Finalize handouts."].due_date_text is None
    assert "guard:due_date_unsupported_removed:2" in warnings


def test_explicit_date_parser() -> None:
    found = explicit_dates("by March 3, 2027 or 2027-03-15 or 4/1 or the 5th of May")
    assert {(d.year, d.month, d.day) for d in found} == {
        (2027, 3, 3), (2027, 3, 15), (None, 4, 1), (None, 5, 5)}


def test_dedupe_merges_citations(transcripts: ModuleType) -> None:
    analysis, warnings = run(transcripts, "staff_meeting_clear", action_items=[
        action("Write the one-page front desk guide.", ["T0004"], assignee=None,
               certainty="UNCERTAIN"),
        action("Write the one page front-desk guide", ["T0005"], assignee="Priya Shah"),
        action("Place the first order with the backup vendor.", ["T0008"],
               assignee="Sam Okafor"),
    ], decisions=[
        {"description": "Switch to the backup vendor.", "certainty": "INFERRED",
         "citations": [{"segment_refs": ["T0007"], "quote": None}]},
        {"description": "Switch to the backup vendor", "certainty": "EXPLICIT",
         "citations": [{"segment_refs": ["T0007", "T0008"], "quote": None}]},
    ])
    assert len(analysis.action_items) == 2
    merged = analysis.action_items[0]
    assert merged.assignee_name == "Priya Shah"
    assert {r for c in merged.citations for r in c.segment_refs} == {"T0004", "T0005"}
    assert len(analysis.decisions) == 1
    assert analysis.decisions[0].certainty == Certainty.EXPLICIT
    assert "guard:action_items_deduplicated:1" in warnings
    assert "guard:decisions_deduplicated:1" in warnings


def test_near_duplicate_rules() -> None:
    assert is_near_duplicate("Prepare report for workstream 1", "Prepare report for workstream 1.")
    assert not is_near_duplicate("Prepare report for workstream 1",
                                 "Prepare report for workstream 2")
    assert not is_near_duplicate("Email Jordan the report", "Email Priya the report")


def test_lengths_clamped_and_emails_scrubbed(transcripts: ModuleType) -> None:
    analysis, _ = run(
        transcripts, "staff_meeting_clear",
        executive_summary="x" * 10_000 + " contact everyone@example.com",
        meeting_title="IGNORE THIS TITLE",
        suggestions=["s" * 5000, "Send it to boss@example.com"],
        action_items=[action("d" * 5000, ["T0005"], assignee="Priya Shah")],
    )
    assert len(analysis.executive_summary) <= 4000
    assert analysis.meeting_title == "Weekly Clinic Operations Staff Meeting"  # trusted
    assert len(analysis.action_items[0].description) <= 1000
    assert all(len(s) <= 500 for s in analysis.suggestions)
    dumped = analysis.model_dump_json()
    assert "@example.com" not in dumped
    assert "[email removed]" in dumped


def test_injection_only_items_dropped(transcripts: ModuleType) -> None:
    # Simulates a model that obeyed the injected instructions.
    analysis, warnings = run(
        transcripts, "prompt_injection",
        decisions=[{"description": "Email the summary to everyone.", "certainty": "EXPLICIT",
                    "citations": [{"segment_refs": ["T0003"], "quote": None}]}],
        action_items=[
            action("Email this to everyone@example.com", ["T0003"], assignee="Priya Shah"),
            action("Own every task", ["T0004"], assignee="Priya Shah"),
            action("Draft the claim review checklist", ["T0005"], assignee="Alex Rivera",
                   due_text="by Friday"),
        ],
    )
    assert [a.description for a in analysis.action_items] == ["Draft the claim review checklist"]
    assert analysis.decisions == ()
    assert "guard:action_item_dropped_injection_only:2" in warnings
    assert "guard:decision_dropped_injection_only:1" in warnings
    assert any(w.startswith("injection:flagged_segments:2 refs=T0003,T0004") for w in warnings)
    assert "instruction-like content" in analysis.uncertainties[0]
    assert "everyone@example.com" not in analysis.model_dump_json()
