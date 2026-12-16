"""Scenario 4 — the organizer cancels the meeting.

Acceptance criteria:
* incremental sync delivers the cancelled event (minimal payload) -> instance CANCELLED;
* no transcript retrieval, AI analysis or delivery happens afterwards, even if a (stale)
  transcript event for the space arrives or the old meeting time passes;
* the cancellation is recorded (state change) and the bot does not PATCH the cancelled event.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines
from .support.people import ORGANIZER


async def test_cancelled_meeting_is_never_processed(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    assert h.state(ev) == "SCHEDULED", explain(h, ev)
    patches_before = len(h.sim.calls_for("calendar.events.patch"))

    h.sim.cancel(ev)
    await h.sync_calendar()
    assert h.state(ev) == "CANCELLED", explain(h, ev)
    assert len(h.sim.calls_for("calendar.events.patch")) == patches_before

    # someone still opens the Meet link at the old time and a transcript is generated
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = h.sim.start_conference(ev, joiners=[ORGANIZER])
    h.sim.end_conference(conf, at=ev.end)
    h.clock.set(ev.end + timedelta(minutes=15))
    tr = h.sim.add_transcript(conf, standard_lines("CANCELLED"))
    await h.transcript_generated(conf, tr)
    await h.advance(hours=2)

    assert h.state(ev) == "CANCELLED", explain(h, ev)
    assert h.ai.call_count == 0
    assert h.sim.calls_for("meet.entries.list") == [], "transcript of cancelled meeting read"
    assert h.db.summaries() == []
    assert h.gmail_sends() == 0 and h.chat_posts() == 0
    assert h.db.deliveries() == []


async def test_cancellation_after_restore_is_reprocessed(make_harness):
    """A cancelled-then-restored event returns to SCHEDULED (lifecycle CANCELLED->SCHEDULED)."""
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.sim.cancel(ev)
    await h.sync_calendar()
    assert h.state(ev) == "CANCELLED"
    h.sim.update_event(ev, status="confirmed")
    await h.sync_calendar()
    assert h.state(ev) in ("SCHEDULED", "INVITED", "ACCEPTED"), explain(h, ev)
