"""Scenario 6 — the meeting ends normally and a summary is produced and delivered.

Acceptance criteria (PILOT: manual approval):
* SCHEDULED -> IN_PROGRESS (conference.started; conference record bound) ->
  AWAITING_TRANSCRIPT (after scheduled end, no `ended` event for invitees) ->
  transcript fileGenerated -> analysis -> PENDING_REVIEW;
* transcript read from Meet REST entries; stored as REFERENCE only (content NULL by default);
* the AI receives the transcript as delimited untrusted *user content* — not in the system
  prompt; exactly one AI call;
* summary persisted (provider/model/prompt version/tokens); decisions + action items with
  segment citations; assignee e-mails only resolved from meeting attendees;
* nothing is sent before approval; after approval exactly one recap e-mail to the organizer;
  delivery SENT; instance COMPLETED; the run is audited end to end.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines, summary_text
from .support.people import ATTENDEE_1, ATTENDEE_2, ORGANIZER


async def test_full_lifecycle_to_completed(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    assert h.state(ev) == "SCHEDULED", explain(h, ev)

    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev)
    row = h.inst(ev)
    assert row["state"] == "IN_PROGRESS", explain(h, ev)
    assert row["conference_record_name"] == conf.name

    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    await h.advance(minutes=10)
    assert h.state(ev) == "AWAITING_TRANSCRIPT", explain(h, ev)
    assert h.ai.call_count == 0

    tr = h.sim.add_transcript(conf, standard_lines("E2E"))
    await h.transcript_generated(conf, tr)
    row = h.inst(ev)
    assert row["state"] == "PENDING_REVIEW", explain(h, ev)

    # transcript source + persistence
    assert h.sim.calls_for("meet.entries.list"), "transcript entries not read from Meet API"
    refs = h.db.transcripts(row["id"])
    assert len(refs) == 1
    assert refs[0]["transcript_name"] == tr.name
    assert refs[0]["source"] == "MEET_API"
    assert refs[0]["content"] is None, "REFERENCE_ONLY must not store transcript text"

    # AI request hygiene
    assert h.ai.call_count == 1
    req = h.ai.calls[0]
    assert "CANARY-E2E" in req.user_content
    assert "CANARY-E2E" not in req.system_prompt, "transcript must not be in the system prompt"

    # summary persisted
    sums = h.db.summaries(row["id"])
    assert len(sums) == 1
    s = sums[0]
    assert s["status"] == "PENDING_REVIEW"
    assert "SUMMARY-MARKER" in summary_text(s)
    assert s["prompt_version"] and s["model"] and s["provider"]
    assert s["input_tokens"] > 0
    items = h.db.action_items(row["id"])
    assert len(items) >= 2, f"expected grounded action items, got {items}"
    attendees = {ORGANIZER, ATTENDEE_1, ATTENDEE_2}
    for it in items:
        assert it["segment_refs"], f"action item without citation: {it}"
        assert it["assignee_email"] in (None, *attendees)
    jordan = [it for it in items if "rollout checklist" in it["description"]]
    assert jordan and jordan[0]["assignee_email"] in (None, ATTENDEE_1)

    # nothing delivered before approval
    await h.advance(hours=1)
    assert h.gmail_sends() == 0 and h.chat_posts() == 0
    assert h.state(ev) == "PENDING_REVIEW"

    r = await h.approve(row["id"])
    assert r.status_code in (200, 202), f"approve failed {r.status_code} {r.text}"
    await h.reconcile()
    assert h.state(ev) == "COMPLETED", explain(h, ev)

    mails = h.sim.sent_emails
    assert len(mails) == 1, f"expected one recap e-mail, got {[m.to for m in mails]}"
    m = mails[0]
    assert m.all_recipients == [ORGANIZER]
    assert "SUMMARY-MARKER" in (m.text + m.html)
    assert ev.summary.split(" (")[0] in m.subject or "summary" in m.subject.lower()
    email_rows = [d for d in h.db.deliveries(row["id"]) if d["channel"] == "EMAIL"]
    assert [d["status"] for d in email_rows] == ["SENT"]
    assert email_rows[0]["provider_message_id"] == m.gmail_id

    for action in ("INVITATION_RECEIVED", "TRANSCRIPT_ACCESSED", "AI_ANALYSIS_COMPLETED",
                   "SUMMARY_APPROVED", "DELIVERY_SENT"):
        assert h.db.audit(action), f"missing audit event {action}"
