"""Scenario 30 — a full run under every duplicate trigger at once.

Duplicated: Calendar pushes (several message numbers), conference.started (same ce-id),
transcript.fileGenerated (same and different ce-ids), scheduler reconcile, Cloud Tasks
``run-job`` redelivery for every job, double approval, repeated reconciliation the next day.
Acceptance criteria (cost + delivery): exactly ONE AI analysis (no duplicate AI charges),
ONE summary, ONE accept PATCH, ONE subscription, ONE e-mail, ONE Chat message (requestId
deduplicated), unique delivery rows.
"""

from __future__ import annotations

from datetime import timedelta

from .simulator.push import conference_started_envelope
from .support.flows import explain, invite, standard_lines
from .support.people import ATTENDEE_1, CHAT_SPACE, ORGANIZER


async def test_full_run_without_duplicate_ai_or_delivery(make_harness):
    h = await make_harness("PILOT", chat_space_allowlist=[CHAT_SPACE],
                           chat_opt_in=True)
    h.sim.chat_spaces[CHAT_SPACE] = [ORGANIZER]  # organizer-only policy: all members authorized
    ev = await invite(h, attendees=[ATTENDEE_1])
    for _ in range(3):
        await h.calendar_push()
    await h.reconcile()
    await h.reconcile()

    h.clock.set(ev.start + timedelta(minutes=1))
    conf = await h.conference_started(ev, ce_id="dup-started")
    env = conference_started_envelope(conf, subscription_name=h.subscription_for(
        conf.space.name), ce_id="dup-started", ce_time=conf.start)
    await h.deliver_meet_event(env)
    h.clock.set(ev.end)
    h.sim.end_conference(conf, at=ev.end)
    await h.advance(minutes=5)
    await h.advance(minutes=5)
    h.clock.advance(minutes=10)
    tr = h.sim.add_transcript(conf, standard_lines("ONCE"))
    for ce in ("dup-file", "dup-file", "dup-file-other"):
        await h.transcript_generated(conf, tr, ce_id=ce)
    for job in h.db.jobs():
        await h.internal("/internal/tasks/run-job", {"job_id": str(job["id"])})
    await h.drain()
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)

    inst = h.inst(ev)
    r1 = await h.approve(inst["id"])
    r2 = await h.approve(inst["id"])
    assert r1.status_code in (200, 202)
    assert r2.status_code in (200, 202, 409)
    await h.reconcile()
    for job in h.db.jobs():
        await h.internal("/internal/tasks/run-job", {"job_id": str(job["id"])})
    await h.drain()
    await h.advance(hours=24)
    await h.calendar_push()

    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert h.ai.call_count == 1, f"AI charged {h.ai.call_count} times"
    assert len(h.db.summaries()) == 1
    assert len([c for c in h.sim.calls_for("calendar.events.patch") if c.status == 200]) == 1
    assert len([c for c in h.sim.calls_for("events.subscriptions.create")
                if c.status == 200]) == 1
    assert len(h.sim.sent_emails) == 1, [m.to for m in h.sim.sent_emails]
    assert len(h.sim.chat_posts) == 1
    keys = [(d["kind"], d["channel"], d["recipient"]) for d in h.db.deliveries()]
    assert len(keys) == len(set(keys))
    assert all(d["status"] == "SENT" for d in h.db.deliveries()), h.db.deliveries()
