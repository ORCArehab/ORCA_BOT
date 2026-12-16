"""Extra — transcript source fallback and transient Google errors.

* Meet REST transcripts are not readable by the bot (it never joined: 403), but the transcript
  Doc attached to the Calendar event is -> summary built from the Docs fallback
  (source DOCS_ATTACHMENT), exactly one analysis;
* transient Meet 503 on transcript retrieval is retried and succeeds.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines, summary_text


async def test_docs_attachment_fallback(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev)
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    await h.advance(minutes=5)
    tr = h.sim.add_transcript(conf, standard_lines("DOCS"))
    h.sim.attach_transcript_doc(ev, tr, conf)
    await h.calendar_push()  # Google notifies the event change (attachment added)
    for op in ("meet.transcripts.list", "meet.transcripts.get", "meet.entries.list"):
        h.sim.fault(op, 403, times=None, message="The caller does not have permission")
    h.clock.advance(minutes=10)
    await h.transcript_generated(conf, tr)
    for _ in range(8):
        if h.state(ev) == "PENDING_REVIEW":
            break
        await h.advance(minutes=15)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.sim.calls_for("docs.documents.get") or h.sim.calls_for("drive.files.export")
    refs = h.db.transcripts(h.inst(ev)["id"])
    assert any(r["source"] == "DOCS_ATTACHMENT" and r["docs_document_id"] == tr.document_id
               for r in refs), refs
    assert h.ai.call_count == 1
    assert "CANARY-DOCS" in h.ai.calls[0].user_content
    assert "SUMMARY-MARKER" in summary_text(h.db.summaries()[0])


async def test_transient_meet_errors_are_retried(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.sim.fault("meet.transcripts.list", 503, times=2)
    await h.run_meeting(ev, standard_lines("FLAKY"))
    for _ in range(8):
        if h.state(ev) == "PENDING_REVIEW":
            break
        await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 1
