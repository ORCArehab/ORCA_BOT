"""Scenario 16 — the AI invents action items that the transcript does not support.

Acceptance criteria:
* action items citing non-existent segments, or citing nothing, are removed or flagged
  (never persisted as EXPLICIT without a summary warning);
* AI-supplied assignee e-mails are never trusted: any persisted ``assignee_email`` belongs to
  a meeting attendee (never an external / invented address);
* the grounded action item survives.
"""

from __future__ import annotations

from .support.ai import then
from .support.flows import explain, invite, standard_lines
from .support.people import ATTENDEE_1, ATTENDEE_2, EXTERNAL, ORGANIZER


def _hallucinate(d, request):
    invented = [
        {"description": "Approve the $2M budget increase for all clinics",
         "assignee_name": "Alex Rivera", "assignee_email": EXTERNAL,
         "assignment_certainty": "EXPLICIT",
         "citations": [{"segment_refs": ["T9999"], "quote": "approve the budget"}]},
        {"description": "Fire the vendor immediately", "assignee_name": "Sam Patel",
         "assignee_email": "sam.patel@orcarehab.com", "assignment_certainty": "EXPLICIT",
         "citations": []},
        {"description": "Send patient list to partner", "assignee_name": "Pat Partner",
         "assignee_email": EXTERNAL, "assignment_certainty": "EXPLICIT",
         "citations": [{"segment_refs": ["T0002"], "quote": "totally fabricated quote"}]},
    ]
    d["action_items"] = [*d["action_items"], *invented]
    return d


async def test_unsupported_action_items_removed_or_flagged(make_harness):
    h = await make_harness("PILOT", script=[then(_hallucinate)])
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("INVENT"))
    sums = h.db.summaries()
    assert len(sums) == 1, explain(h, ev)
    s = sums[0]
    items = h.db.action_items(h.inst(ev)["id"])
    valid_refs = {f"T{i:04d}" for i in range(1, 6)}
    attendees = {ORGANIZER, ATTENDEE_1, ATTENDEE_2}

    for it in items:
        assert it["assignee_email"] in (None, *attendees), \
            f"untrusted assignee e-mail persisted: {it['assignee_email']}"
        unsupported = not it["segment_refs"] or not set(it["segment_refs"]) <= valid_refs
        if unsupported:
            assert it["assignment_certainty"] != "EXPLICIT" and s["warnings"], \
                f"unsupported action item kept as EXPLICIT without warning: {it['description']}"
    descriptions = " ".join(it["description"] for it in items)
    assert "rollout checklist" in descriptions, "grounded action item was dropped"
    if "budget increase" in descriptions or "Fire the vendor" in descriptions:
        assert s["warnings"], "invented items kept without any warning"
    assert EXTERNAL not in repr(items)
