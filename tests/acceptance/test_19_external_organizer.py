"""Scenario 19 — an EXTERNAL organizer invites the bot.

The external organizer is even placed on the pilot allowlist so that the external-organizer
rule itself is tested. Acceptance criteria:
* instance SKIPPED with skip_reason EXTERNAL_ORGANIZER; INVITATION_REJECTED audited;
* the bot does NOT accept (no Calendar PATCH);
* nothing about the meeting is fetched from Meet, no subscription is created, a transcript
  event for the space is ignored; no AI call; nothing is sent to anybody.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines
from .support.people import ATTENDEE_1, EXTERNAL_ORGANIZER, ORGANIZER


async def test_external_organizer_is_skipped_and_nothing_fetched(make_harness):
    h = await make_harness("PILOT", pilot_organizer_allowlist=[ORGANIZER, EXTERNAL_ORGANIZER])
    ev = await invite(h, organizer=EXTERNAL_ORGANIZER, attendees=[ATTENDEE_1, ORGANIZER],
                      summary="Vendor demo (synthetic)")
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "EXTERNAL_ORGANIZER"
    assert h.db.audit("INVITATION_REJECTED")
    assert h.sim.calls_for("calendar.events.patch") == []
    assert h.sim.bot_response(ev) == "needsAction"
    assert h.sim.calls_for("meet.*") == [], "Meet API called for an external meeting"
    assert h.sim.calls_for("events.subscriptions.create") == []

    # The meeting happens anyway and Google announces a transcript on the space.
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = h.sim.start_conference(ev)
    h.sim.end_conference(conf, at=ev.end)
    h.clock.set(ev.end + timedelta(minutes=10))
    tr = h.sim.add_transcript(conf, standard_lines("EXTERNAL"))
    r = await h.deliver_meet_event(h.transcript_envelope(conf, tr))
    assert r.status_code < 500
    await h.advance(hours=2)

    assert h.sim.calls_for("meet.entries.list") == []
    assert h.sim.calls_for("docs.*") == []
    assert h.ai.call_count == 0
    assert h.gmail_sends() == 0 and h.chat_posts() == 0
    assert h.state(ev) == "SKIPPED"
