"""Scenario 22 — notification delivery is retried.

Acceptance criteria:
* transient Gmail 5xx: retried with backoff, eventually SENT exactly once (one message at
  Google), delivery attempts recorded;
* persistent failure: bounded attempts, delivery ends ABANDONED (never SENT), failure audited,
  no infinite retries, no duplicate message;
* permanent 4xx (400 invalid recipient) is not retried as if transient.
"""

from __future__ import annotations

from .support.flows import approve_and_deliver, explain, invite, to_summary


async def _deliver_with_fault(h, ev, *, status, times):
    await to_summary(h, ev)
    h.sim.fault("gmail.messages.send", status, times=times)
    await approve_and_deliver(h, ev)


async def test_transient_failures_then_sent_once(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await _deliver_with_fault(h, ev, status=500, times=2)
    for _ in range(12):
        if h.state(ev) == "COMPLETED":
            break
        await h.advance(minutes=15)
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert len(h.sim.sent_emails) == 1
    email = [d for d in h.db.deliveries() if d["channel"] == "EMAIL"]
    assert len(email) == 1 and email[0]["status"] == "SENT"
    assert email[0]["attempts"] >= 3


async def test_persistent_failure_is_abandoned(make_harness):
    h = await make_harness("PILOT", job_max_attempts=3)
    ev = await invite(h)
    await _deliver_with_fault(h, ev, status=503, times=None)
    for _ in range(16):
        await h.advance(hours=1)
    email = [d for d in h.db.deliveries() if d["channel"] == "EMAIL"]
    assert len(email) == 1
    assert email[0]["status"] == "ABANDONED", explain(h, ev)
    assert h.sim.sent_emails == []
    sends = len(h.sim.calls_for("gmail.messages.send"))
    assert sends <= 10, f"{sends} send attempts — retries not bounded"
    assert h.db.audit("DELIVERY_FAILED")
    await h.advance(hours=6)
    assert len(h.sim.calls_for("gmail.messages.send")) == sends, "retried after ABANDONED"


async def test_permanent_4xx_not_retried_endlessly(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await _deliver_with_fault(h, ev, status=400, times=None)
    for _ in range(8):
        await h.advance(hours=1)
    assert len(h.sim.calls_for("gmail.messages.send")) <= 2
    email = [d for d in h.db.deliveries() if d["channel"] == "EMAIL"]
    assert email and email[0]["status"] in ("ABANDONED", "FAILED"), email
    assert h.sim.sent_emails == []
