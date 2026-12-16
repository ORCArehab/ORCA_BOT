"""Scenario 10 — duplicate notifications (at-least-once delivery from Google / Cloud Tasks).

Acceptance criteria:
* the same Calendar push (same channel + message number) twice -> one sync job, one instance,
  one acceptance PATCH; both requests answered 2xx (no Google retry storm);
* the same Pub/Sub message (same ce-id) delivered 3x -> one HANDLE_MEET_EVENT job;
* the same transcript announced under a DIFFERENT ce-id -> still one analysis;
* Cloud Tasks re-delivering ``run-job`` for an already-finished job -> no re-execution;
* totals: 1 AI call, 1 summary.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, standard_lines


async def test_duplicate_deliveries_are_idempotent(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, sync=False)
    await h.ensure_watch()
    await h.calendar_push(state="sync", message_number=1)
    r1 = await h.calendar_push(message_number=2)
    r2 = await h.calendar_push(message_number=2)
    assert r1.status_code < 300 and r2.status_code < 300
    keys = [j["idempotency_key"] for j in h.db.jobs("CALENDAR_SYNC")
            if j["idempotency_key"].endswith(":2")]
    assert len(keys) == 1, f"duplicate push created {len(keys)} sync jobs"
    assert len([i for i in h.db.instances() if i["calendar_event_id"] == ev.id]) == 1
    assert len(h.sim.calls_for("calendar.events.patch")) == 1

    h.clock.set(ev.start + timedelta(minutes=1))
    await h.conference_started(ev, ce_id="ce-started-1")
    conf = next(iter(h.sim.conferences.values()))
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    await h.advance(minutes=5)
    tr = h.sim.add_transcript(conf, standard_lines("DUP"))

    env = h.transcript_envelope(conf, tr, ce_id="ce-file-1")
    for _ in range(3):
        resp = await h.deliver_meet_event(env)
        assert resp.status_code < 300, resp.text
    handle_jobs = [j for j in h.db.jobs("HANDLE_MEET_EVENT")
                   if "ce-file-1" in j["idempotency_key"]]
    assert len(handle_jobs) == 1, f"{len(handle_jobs)} jobs for one ce-id"

    await h.transcript_generated(conf, tr, ce_id="ce-file-2-different-id")
    await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 1, f"AI called {h.ai.call_count}x for one transcript"
    assert len(h.db.summaries()) == 1
    assert len(h.db.jobs("ANALYZE_MEETING")) == 1

    for job in h.db.jobs():
        for _ in range(2):
            r = await h.internal("/internal/tasks/run-job", {"job_id": str(job["id"])})
            assert r.status_code < 500, r.text
    await h.drain()
    assert h.ai.call_count == 1
    assert len(h.db.summaries()) == 1
    assert len(h.sim.calls_for("calendar.events.patch")) == 1
    assert len([c for c in h.sim.calls_for("events.subscriptions.create")
                if c.status == 200]) == 1
