"""Scenario 11 — notifications arrive out of order.

Acceptance criteria:
* ``transcript.fileGenerated`` before ``conference.started`` (Pub/Sub has no ordering) ->
  the meeting is still analysed exactly once; the late ``started`` event does not move the
  instance backwards (no IN_PROGRESS after PENDING_REVIEW) nor trigger re-analysis;
* a Calendar push with an OLDER message number than one already processed is dropped by the
  monotonic replay guard (no sync job for it), and answered 2xx.
"""

from __future__ import annotations

from datetime import timedelta

from .simulator.push import conference_started_envelope
from .support.flows import explain, invite, standard_lines


async def test_file_generated_before_conference_started(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = h.sim.start_conference(ev)  # started event NOT delivered yet
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    h.clock.advance(minutes=10)
    tr = h.sim.add_transcript(conf, standard_lines("OOO"))
    await h.transcript_generated(conf, tr)
    await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.inst(ev)["conference_record_name"] == conf.name

    late = conference_started_envelope(conf, subscription_name=h.subscription_for(
        conf.space.name), ce_time=conf.start)
    r = await h.deliver_meet_event(late)
    assert r.status_code < 300
    await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", "late conference.started moved state backwards"
    assert h.ai.call_count == 1
    assert len(h.db.summaries()) == 1


async def test_calendar_push_replay_guard(make_harness):
    h = await make_harness("PILOT")
    await invite(h)
    ch = h.active_channel()
    assert ch is not None
    await h.calendar_push(message_number=10)
    jobs_before = {j["idempotency_key"] for j in h.db.jobs("CALENDAR_SYNC")}
    r = await h.calendar_push(message_number=7)
    assert r.status_code < 300, "stale push should be acknowledged, not error"
    new = {j["idempotency_key"] for j in h.db.jobs("CALENDAR_SYNC")} - jobs_before
    assert not new, f"stale message number triggered sync jobs: {new}"
