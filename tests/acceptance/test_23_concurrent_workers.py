"""Scenario 23 — two workers (two Cloud Run instances) process the same meeting concurrently.

Two independent containers share the database, the Google tenant and the AI provider. They
drain the queue at the same time and Cloud Tasks additionally double-delivers ``run-job``.
Acceptance criteria: exactly ONE AI analysis, ONE summary row, ONE e-mail; every job ends in
a single final state; ConcurrencyConflicts are handled (no unhandled exception).
"""

from __future__ import annotations

import asyncio

from .support.ai import ScriptedProvider, grounded_analysis
from .support.flows import explain, invite, standard_lines


def _slow(request, schema):
    async def _b():
        await asyncio.sleep(0.3)  # keep both workers inside the critical section together
        return grounded_analysis(request, schema)

    return _b()


async def test_two_workers_one_analysis_one_delivery(make_harness):
    provider = ScriptedProvider(default=_slow)
    h = await make_harness("PILOT", provider=provider)
    h2 = await make_harness("PILOT", provider=provider, sim=h.sim, clock=h.clock)
    ev = await invite(h)

    conf, tr = await h.run_meeting(ev, standard_lines("RACE"), deliver_event=False)
    r = await h.deliver_meet_event(h.transcript_envelope(conf, tr), drain=False)
    assert r.status_code < 300
    await asyncio.gather(h.drain(), h2.drain(), h.drain(container=h2.container))
    for j in h.db.jobs():
        await asyncio.gather(
            h.internal("/internal/tasks/run-job", {"job_id": str(j["id"])}),
            h2.internal("/internal/tasks/run-job", {"job_id": str(j["id"])}))
    await asyncio.gather(h.drain(), h2.drain())

    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert provider.call_count == 1, f"{provider.call_count} AI analyses for one meeting"
    assert len(h.db.summaries()) == 1

    inst = h.inst(ev)
    a1, a2 = await asyncio.gather(h.approve(inst["id"], drain=False),
                                  h2.approve(inst["id"], drain=False))
    assert {a1.status_code, a2.status_code} <= {200, 202, 409}, (a1.text, a2.text)
    await asyncio.gather(h.drain(), h2.drain())
    await asyncio.gather(h.reconcile(), h2.reconcile())
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert len(h.sim.sent_emails) == 1, f"{len(h.sim.sent_emails)} e-mails sent"
    assert len(h.db.deliveries()) == len({(d["channel"], d["recipient"], d["kind"])
                                          for d in h.db.deliveries()})
    assert all(j["status"] in ("SUCCEEDED", "CANCELLED") for j in h.db.jobs()
               if j["job_type"] in ("ANALYZE_MEETING", "DISTRIBUTE_SUMMARY")), explain(h, ev)
