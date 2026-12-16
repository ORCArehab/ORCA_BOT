"""Scenario 9 — the bot is denied access to the transcript (Meet REST and Docs fallback).

Acceptance criteria:
* PERMISSION_DENIED from Meet transcripts + 403 on the attached transcript Doc ->
  instance SKIPPED / TRANSCRIPT_ACCESS_DENIED (not FAILED-and-retried forever);
* audited (TRANSCRIPT_ACCESS_DENIED); no AI call; no summary;
* at most one organizer notice (kind TRANSCRIPT_ACCESS_DENIED) to the organizer only;
* Google is not hammered: transcript reads are bounded after the decision.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines
from .support.people import ORGANIZER


async def test_access_denied_is_terminal_and_audited(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev)
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    tr = h.sim.add_transcript(conf, standard_lines("DENIED"))
    h.sim.attach_transcript_doc(ev, tr, conf)
    assert tr.document_id
    h.sim.doc_denied.add(tr.document_id)
    for op in ("meet.transcripts.list", "meet.transcripts.get", "meet.entries.list"):
        h.sim.fault(op, 403, times=None,
                    message="The caller does not have permission")
    await h.advance(minutes=5)
    await h.transcript_generated(conf, tr)
    await h.advance(minutes=30)

    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "TRANSCRIPT_ACCESS_DENIED"
    assert h.db.audit("TRANSCRIPT_ACCESS_DENIED"), "denial not audited"
    assert h.ai.call_count == 0
    assert h.db.summaries() == []

    notices = [d for d in h.db.deliveries(row["id"]) if d["kind"] == "TRANSCRIPT_ACCESS_DENIED"]
    assert {d["recipient"] for d in notices} <= {ORGANIZER}
    assert len(h.sim.sent_emails) <= 1
    for m in h.sim.sent_emails:
        assert m.all_recipients == [ORGANIZER]
        assert "CANARY-DENIED" not in m.text + m.html

    reads = len(h.sim.calls_for("meet.*"))
    for _ in range(4):
        await h.advance(hours=1)
    assert len(h.sim.calls_for("meet.*")) == reads, "kept calling Meet after access denied"
