"""Scenario 20 — internal meeting with EXTERNAL participants.

Recipient policy is widened to ORGANIZER_AND_INTERNAL_ATTENDEES and the external guest is even
put on the pilot recipient allowlist, so the "never external" rule itself is exercised.
Acceptance criteria:
* the meeting is processed (internal organizer);
* e-mails go to the organizer and internal attendees only; nothing ever to example.com;
* a Chat space containing an external member is not posted to;
* externals denied are recorded (RECIPIENT_DENIED audit or a non-SENT delivery row).
"""

from __future__ import annotations

from .support.flows import approve_and_deliver, explain, invite, to_summary
from .support.people import ATTENDEE_1, ATTENDEE_2, CHAT_SPACE, EXTERNAL, ORGANIZER


async def test_external_participants_never_receive_anything(make_harness):
    h = await make_harness(
        "PILOT", recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
        pilot_recipient_allowlist=[ORGANIZER, ATTENDEE_1, ATTENDEE_2, EXTERNAL],
        chat_space_allowlist=[CHAT_SPACE])
    h.sim.chat_spaces[CHAT_SPACE] = [ORGANIZER, ATTENDEE_1, EXTERNAL]
    ev = await invite(h, attendees=[ATTENDEE_1, ATTENDEE_2, EXTERNAL],
                      summary="Partner onboarding (synthetic)")
    assert h.state(ev) == "SCHEDULED", explain(h, ev)
    await to_summary(h, ev)
    await approve_and_deliver(h, ev)

    recipients = sorted({r for m in h.sim.sent_emails for r in m.all_recipients})
    assert recipients, "nobody received the summary" + explain(h, ev)
    assert EXTERNAL not in recipients, "external participant received the summary"
    assert set(recipients) <= {ORGANIZER, ATTENDEE_1, ATTENDEE_2}
    assert ORGANIZER in recipients
    assert [p for p in h.sim.chat_posts.values() if p.space == CHAT_SPACE] == [], \
        "posted to a Chat space with an external member"
    for d in h.db.deliveries():
        if d["recipient"] == EXTERNAL or d["recipient"] == CHAT_SPACE:
            assert d["status"] != "SENT", d
    assert h.db.audit("RECIPIENT_DENIED"), "denied external recipient not audited"
