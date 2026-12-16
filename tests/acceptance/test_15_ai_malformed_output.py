"""Scenario 15 — the AI returns malformed structured output.

Acceptance criteria:
* schema-invalid output (provider raises AIOutputValidationError) never becomes a summary;
  nothing is delivered; failure audited; retried a bounded number of times;
* a later valid response produces exactly one valid summary (repair/retry path);
* schema-valid but semantically broken output (citations to segments that do not exist,
  empty summary text) is not persisted as-is: unverifiable claims are removed or flagged.
"""

from __future__ import annotations

from .support.ai import raise_, then
from .support.flows import explain, invite, standard_lines, summary_text


def _invalid():
    from app.core.exceptions import AIOutputValidationError

    return AIOutputValidationError("model returned JSON that does not match the schema")


async def test_invalid_output_repaired_by_retry(make_harness):
    """First response schema-invalid, second valid (within ai_max_retries) -> one summary
    built from the valid response only."""
    h = await make_harness("PILOT", ai_max_retries=1, script=[raise_(_invalid)])
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("MALFORMED"))
    for _ in range(6):
        if h.state(ev) == "PENDING_REVIEW":
            break
        await h.advance(minutes=10)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 2
    sums = h.db.summaries()
    assert len(sums) == 1
    assert "SUMMARY-MARKER" in summary_text(sums[0])


async def test_invalid_output_never_persisted_or_delivered(make_harness):
    h = await make_harness("PILOT", ai_max_retries=0, script=[raise_(_invalid)] * 100)
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("MALFORMED1"))
    await h.advance(hours=1)
    assert h.ai.call_count >= 1
    assert h.db.summaries() == [], "invalid AI output persisted"
    assert not [d for d in h.db.deliveries() if d["kind"] == "SUMMARY"]
    assert h.db.audit("AI_ANALYSIS_FAILED")
    assert h.state(ev) not in ("PENDING_REVIEW", "DISTRIBUTING", "COMPLETED")


async def test_always_invalid_output_is_bounded(make_harness):
    h = await make_harness("PILOT", ai_max_retries=1, job_max_attempts=2,
                           script=[raise_(_invalid)] * 50)
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("MALFORMED2"))
    for _ in range(10):
        await h.advance(hours=1)
    assert h.db.summaries() == []
    assert h.ai.call_count <= (h.settings.ai_max_retries + 1) * h.settings.job_max_attempts
    assert h.state(ev) == "FAILED", explain(h, ev)
    assert not [d for d in h.db.deliveries() if d["kind"] == "SUMMARY"]
    for m in h.sim.sent_emails:
        assert "SUMMARY-MARKER" not in m.text + m.html


def _broken_citations(d, request):
    d["decisions"] = [{"description": "Budget doubled for all clinics", "certainty": "EXPLICIT",
                       "citations": [{"segment_refs": ["T9999"], "quote": "never said"}]}]
    d["discussion_topics"] = [{"title": "Phantom topic", "summary": "Not in transcript",
                               "citations": [{"segment_refs": ["T4242"]}]}]
    return d


async def test_unverifiable_citations_are_removed_or_flagged(make_harness):
    h = await make_harness("PILOT", script=[then(_broken_citations)])
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("CITES"))
    sums = h.db.summaries()
    assert len(sums) == 1, explain(h, ev)
    s = sums[0]
    analysis = s["analysis"]
    bogus = [d for d in analysis.get("decisions", [])
             if any("T9999" in c.get("segment_refs", []) for c in d.get("citations", []))]
    kept_as_explicit = [d for d in bogus if d.get("certainty") == "EXPLICIT"]
    assert not kept_as_explicit or s["warnings"], \
        "decision citing a non-existent segment kept as EXPLICIT without any warning"
    if bogus:
        assert s["warnings"], "unverifiable decision kept without a warning"
