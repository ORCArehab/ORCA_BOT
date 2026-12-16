"""Scenario 7 — the transcript is delayed (and its fileGenerated event is lost).

Acceptance criteria:
* while the Meet transcript is still being generated (state STARTED/ENDED, no file), the
  instance waits in AWAITING_TRANSCRIPT and the AI is NOT called on partial content;
* the app polls (CHECK_TRANSCRIPT) on its own schedule — it does not depend on the event;
* once the transcript reaches FILE_GENERATED the meeting is analysed exactly once;
* polling stops after success (no further transcript reads).
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines


async def test_delayed_transcript_is_picked_up_by_polling(make_harness):
    h = await make_harness("PILOT", transcript_poll_interval_minutes=15)
    ev = await invite(h)
    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev)
    tr = h.sim.add_transcript(conf, standard_lines("DELAYED"), state="STARTED")
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end, finalize_transcripts=False)  # still processing
    await h.advance(minutes=5)
    assert h.state(ev) == "AWAITING_TRANSCRIPT", explain(h, ev)

    for _ in range(4):  # one hour of polling without a file
        await h.advance(minutes=15)
        assert h.ai.call_count == 0, "AI ran before the transcript file was generated"
        assert h.state(ev) == "AWAITING_TRANSCRIPT", explain(h, ev)
    assert h.db.jobs("CHECK_TRANSCRIPT"), "no transcript polling jobs scheduled"
    reads_before = len(h.sim.calls_for("meet.transcripts.list"))
    assert reads_before >= 2, "transcript availability was not polled"

    h.sim.finish_transcript(tr)  # Google finishes; the Pub/Sub event is LOST
    for _ in range(4):
        await h.advance(minutes=15)
        if h.state(ev) == "PENDING_REVIEW":
            break
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 1
    assert len(h.db.summaries(h.inst(ev)["id"])) == 1

    reads_after_success = len(h.sim.calls_for("meet.transcripts.list"))
    await h.advance(hours=3)
    assert len(h.sim.calls_for("meet.transcripts.list")) == reads_after_success, \
        "polling continued after the transcript was processed"
    assert h.ai.call_count == 1
