"""Scenario 3 — the organizer reschedules the meeting.

Acceptance criteria:
* the SAME meeting instance row is updated (new start/end, higher calendar sequence); no
  duplicate instance;
* the instance stays SCHEDULED; passing the OLD end time does not start transcript waiting;
* a conference at the NEW time is associated with the instance and summarised normally;
* the bot is not re-invited/re-accepted unnecessarily (still accepted).
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines
from .support.people import ORGANIZER


async def test_reschedule_updates_instance_and_follows_new_time(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, start_in_minutes=60)
    first = h.inst(ev)
    assert first["state"] == "SCHEDULED", explain(h, ev)
    old_end = ev.end

    new_start = ev.start + timedelta(days=2, hours=1)
    h.sim.reschedule(ev, new_start)
    await h.sync_calendar()

    rows = [i for i in h.db.instances() if i["calendar_event_id"] == ev.id]
    assert len(rows) == 1, "reschedule must not create another instance"
    row = rows[0]
    assert row["id"] == first["id"]
    assert row["start_time"] == new_start and row["end_time"] == ev.end
    assert row["calendar_sequence"] == ev.sequence
    assert row["state"] == "SCHEDULED"
    assert h.sim.bot_response(ev) == "accepted"

    # old meeting time passes: nothing must happen
    h.clock.set(old_end + timedelta(hours=2))
    await h.reconcile()
    assert h.state(ev) == "SCHEDULED", "instance moved on using the stale (old) end time" + \
        explain(h, ev)
    assert h.ai.call_count == 0

    # meeting happens at the new time
    conf, _ = await h.run_meeting(ev, standard_lines("RESCHED"))
    await h.advance(minutes=1)
    row = h.inst(ev)
    assert row["conference_record_name"] == conf.name, explain(h, ev)
    assert row["state"] == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 1
    assert h.db.summaries(row["id"]), "no summary for rescheduled meeting"
    assert row["organizer_email"] == ORGANIZER
