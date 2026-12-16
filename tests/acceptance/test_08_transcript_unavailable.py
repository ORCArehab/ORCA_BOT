"""Scenario 8 — transcription was never enabled: transcript unavailable.

Acceptance criteria:
* after ``transcript_wait_max_hours`` the instance becomes SKIPPED / NO_TRANSCRIPT;
* no AI call; no summary;
* the ORGANIZER (only) receives exactly ONE controlled notice — idempotent across further
  reconciliations; delivery recorded as kind NO_TRANSCRIPT;
* polling stops once SKIPPED.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite
from .support.people import ORGANIZER


async def test_no_transcript_skips_and_notifies_organizer_once(make_harness):
    h = await make_harness("PILOT", transcript_wait_max_hours=6,
                           transcript_poll_interval_minutes=30)
    ev = await invite(h)
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev)
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    await h.advance(minutes=5)
    assert h.state(ev) == "AWAITING_TRANSCRIPT", explain(h, ev)

    for _ in range(8):  # 8 hours > 6 hour wait budget
        await h.advance(hours=1)
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "NO_TRANSCRIPT"
    assert h.ai.call_count == 0
    assert h.db.summaries() == []

    notices = [d for d in h.db.deliveries(row["id"]) if d["kind"] == "NO_TRANSCRIPT"]
    assert len(notices) >= 1, "organizer was not notified" + explain(h, ev)
    assert {d["recipient"] for d in notices} == {ORGANIZER}
    assert len([d for d in notices if d["channel"] == "EMAIL"]) == 1
    assert len(h.sim.sent_emails) == 1, [m.to for m in h.sim.sent_emails]
    assert h.sim.sent_emails[0].all_recipients == [ORGANIZER]

    polls = len(h.sim.calls_for("meet.transcripts.list"))
    for _ in range(3):
        await h.advance(hours=2)
    assert len(h.sim.sent_emails) == 1, "notice must be sent exactly once"
    assert len(h.sim.calls_for("meet.transcripts.list")) == polls, "polling after SKIPPED"
