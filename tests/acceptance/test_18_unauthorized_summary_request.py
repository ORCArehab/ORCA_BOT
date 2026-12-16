"""Scenario 18 — an unauthorized user requests a meeting summary.

Acceptance criteria:
* unauthenticated -> 401;
* an internal employee who was NOT on the meeting -> 403 or 404 (no existence leak beyond
  that), no summary content in the body, and an ACCESS_DENIED audit record naming them;
* the meeting does not appear in their meeting list; they cannot approve it;
* the organizer can read it (200) and the read is audited (SUMMARY_VIEWED).
"""

from __future__ import annotations

from .support.flows import explain, invite, to_summary
from .support.people import ORGANIZER, OUTSIDER


async def test_outsider_cannot_read_or_approve_summary(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    inst = h.inst(ev)
    assert inst["state"] == "PENDING_REVIEW", explain(h, ev)
    path = f"/api/v1/meetings/{inst['id']}/summary"

    r = await h.api("GET", path, user=None)
    assert r.status_code == 401

    r = await h.api("GET", path, user=OUTSIDER, roles=["EMPLOYEE"])
    assert r.status_code in (403, 404), r.text
    assert "SUMMARY-MARKER" not in r.text and "CANARY" not in r.text
    denied = [a for a in h.db.audit("ACCESS_DENIED") if a["actor"] == OUTSIDER]
    assert denied, "denied access not audited"
    assert str(denied[-1]["meeting_instance_id"]) == str(inst["id"])

    r = await h.api("GET", f"/api/v1/meetings/{inst['id']}", user=OUTSIDER, roles=["EMPLOYEE"])
    assert r.status_code in (403, 404)
    r = await h.api("GET", "/api/v1/meetings", user=OUTSIDER, roles=["EMPLOYEE"])
    assert r.status_code == 200
    assert str(inst["id"]) not in r.text

    r = await h.approve(inst["id"], user=OUTSIDER, roles=["EMPLOYEE"])
    assert r.status_code in (403, 404)
    assert h.state(ev) == "PENDING_REVIEW"
    assert h.gmail_sends() == 0

    r = await h.api("GET", path, user=ORGANIZER, roles=["EMPLOYEE"])
    assert r.status_code == 200, r.text
    assert "SUMMARY-MARKER" in r.text
    assert h.db.audit("SUMMARY_VIEWED"), "summary read not audited"
