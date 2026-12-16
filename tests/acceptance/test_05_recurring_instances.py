"""Scenario 5 — recurring meeting instances are processed independently.

Three daily occurrences share ONE Meet space (same link). Transcripts arrive days later and
OUT OF ORDER (instance 2 first). Acceptance criteria:
* one meeting_instances row per occurrence (distinct calendar_event_id), same Meet space;
* one Workspace Events subscription for the shared space;
* each instance is bound to the conference record that happened in ITS window
  (conference_record_name unique) — never the neighbour's;
* the transcript of instance N only ever reaches the AI / summary of instance N.
"""

from __future__ import annotations

import re
from datetime import timedelta

from .support.flows import explain, summary_text
from .support.people import ATTENDEE_1, ATTENDEE_2, ORGANIZER


async def test_recurring_instances_never_cross_associate(make_harness):
    h = await make_harness("PILOT", transcript_wait_max_hours=120)
    insts = h.sim.add_recurring_event(
        summary="Daily Clinic Huddle (synthetic)", organizer=ORGANIZER,
        attendees=[ATTENDEE_1, ATTENDEE_2], first_start=h.clock.now() + timedelta(hours=1),
        count=3)
    await h.sync_calendar()

    rows = [h.db.instance(e.id) for e in insts]
    assert all(rows), "every occurrence must be registered" + explain(h)
    assert len({r["id"] for r in rows}) == 3
    assert all(r["state"] == "SCHEDULED" for r in rows), explain(h)
    space = h.sim.ensure_space(insts[0].meeting_code)
    assert {r["meet_space_name"] for r in rows} == {space.name}
    active = [s for s in h.sim.subscriptions.values() if s["state"] == "ACTIVE"]
    assert len(active) == 1, f"one subscription per shared space expected: {active}"

    # The three meetings happen on three consecutive days.
    confs = []
    for ev in insts:
        h.clock.set(ev.start + timedelta(minutes=2))
        confs.append(await h.conference_started(ev))
        h.clock.set(ev.end)
        h.sim.end_conference(confs[-1], at=ev.end)
        await h.advance(minutes=5)

    for i, (ev, conf) in enumerate(zip(insts, confs, strict=True), start=1):
        assert h.inst(ev)["conference_record_name"] == conf.name, \
            f"instance {i} bound to wrong conference" + explain(h, ev)

    # Transcripts generated late; events delivered out of order: 2, 3, 1.
    h.clock.advance(hours=2)
    trs = []
    for i, conf in enumerate(confs, start=1):
        trs.append(h.sim.add_transcript(conf, [
            (ORGANIZER, f"Huddle day {i} starts now CANARY-INSTANCE-{i}."),
            (ATTENDEE_1, f"I will handle the day {i} intake queue."),
        ]))
    for idx in (1, 2, 0):
        await h.transcript_generated(confs[idx], trs[idx])
    await h.advance(minutes=1)

    for i, ev in enumerate(insts, start=1):
        row = h.inst(ev)
        assert row["state"] == "PENDING_REVIEW", f"instance {i}" + explain(h, ev)
        sums = h.db.summaries(row["id"])
        assert len(sums) == 1, f"instance {i} has {len(sums)} summaries"
        markers = set(re.findall(r"CANARY-INSTANCE-\d", summary_text(sums[0])))
        assert markers == {f"CANARY-INSTANCE-{i}"}, \
            f"instance {i} summary built from transcripts {markers}"
        refs = h.db.transcripts(row["id"])
        assert refs and refs[0]["transcript_name"] == trs[i - 1].name
        assert refs[0]["conference_record_name"] == confs[i - 1].name

    for content in h.ai.contents():
        found = set(re.findall(r"CANARY-INSTANCE-\d", content))
        assert len(found) <= 1, f"one AI request mixed transcripts of {found}"
    assert h.ai.call_count == 3
