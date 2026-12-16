"""Scenario 26 — an HR meeting is accessed by an unauthorized employee.

Acceptance criteria:
* a meeting titled with HR keywords is classified Sensitivity.HR;
* the HR summary is organizer-only: an attendee (ordinary employee) and an outsider are denied
  (403/404) and audited; the organizer can read it;
* even with an attendee-inclusive recipient policy, only the organizer receives the recap.
"""

from __future__ import annotations

from .support.ai import ScriptedProvider
from .support.flows import approve_and_deliver, explain, invite, to_summary
from .support.people import ATTENDEE_1, ATTENDEE_2, HR_ORGANIZER, OUTSIDER


async def test_hr_summary_is_organizer_only(make_harness):
    # the scripted model stands in for an approved (BAA) provider: name it as allowlisted
    h = await make_harness("PILOT", recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
                           provider=ScriptedProvider(name="mock"))
    ev = await invite(h, organizer=HR_ORGANIZER, attendees=[ATTENDEE_1, ATTENDEE_2],
                      summary="HR disciplinary review (synthetic)")
    inst = h.inst(ev)
    assert inst["sensitivity"] == "HR", explain(h, ev)
    await to_summary(h, ev, [(HR_ORGANIZER, "This is a confidential HR matter CANARY-HR."),
                             (ATTENDEE_1, "I will provide the written statement.")])
    inst = h.inst(ev)
    assert inst["state"] == "PENDING_REVIEW", explain(h, ev)
    path = f"/api/v1/meetings/{inst['id']}/summary"

    for who in (ATTENDEE_1, OUTSIDER):
        r = await h.api("GET", path, user=who, roles=["EMPLOYEE"])
        assert r.status_code in (403, 404), f"{who} read the HR summary ({r.status_code})"
        assert "CANARY-HR" not in r.text
    actors = {a["actor"] for a in h.db.audit("ACCESS_DENIED")}
    assert {ATTENDEE_1, OUTSIDER} <= actors

    r = await h.api("GET", path, user=HR_ORGANIZER, roles=["EMPLOYEE", "HR"])
    assert r.status_code == 200, r.text

    await approve_and_deliver(h, ev, user=HR_ORGANIZER, roles=["EMPLOYEE", "HR"])
    recipients = {r for m in h.sim.sent_emails for r in m.all_recipients}
    assert recipients == {HR_ORGANIZER}, f"HR recap sent to {recipients}"
    assert h.chat_posts() == 0


async def test_hr_meeting_never_sent_to_unapproved_ai_provider(make_harness):
    h = await make_harness("PILOT", provider=ScriptedProvider(name="openai"),
                           ai_provider_allowlist=["mock", "openai"],
                           ai_sensitive_provider_allowlist=["mock"])
    ev = await invite(h, organizer=HR_ORGANIZER, attendees=[ATTENDEE_1],
                      summary="Termination planning (synthetic)")
    await to_summary(h, ev, [(HR_ORGANIZER, "Confidential CANARY-HR2.")])
    assert h.ai.call_count == 0, "HR transcript sent to a provider not approved for HR data"
    row = h.inst(ev)
    assert row["state"] in ("SKIPPED", "FAILED"), explain(h, ev)
    assert h.db.summaries() == []
    for m in h.sim.sent_emails:
        assert "CANARY-HR2" not in m.text + m.html
