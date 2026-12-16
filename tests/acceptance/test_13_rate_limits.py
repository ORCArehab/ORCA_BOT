"""Scenario 13 — Google returns 429 RESOURCE_EXHAUSTED with Retry-After.

Acceptance criteria:
* the operation is retried (in-call backoff or job re-scheduling) and eventually succeeds;
* the retry honours Retry-After: the next attempt is not issued before the advertised delay
  (measured on the wall clock for in-call sleeps, or the injected clock for re-scheduled jobs);
* the job is not failed permanently; no duplicate side effects (one accept, one e-mail).
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import approve_and_deliver, explain, invite, standard_lines, to_summary


def _respects_retry_after(first, second, seconds: float) -> bool:
    wall = second.mono_at - first.mono_at
    clock = (second.clock_at - first.clock_at).total_seconds()
    return wall >= seconds * 0.9 or clock >= seconds


async def _settle(h, ev, *, done, steps: int = 10) -> None:
    for _ in range(steps):
        if done():
            return
        await h.advance(seconds=30)


async def test_calendar_429_is_retried_after_retry_after(make_harness):
    h = await make_harness("PILOT")
    await h.ensure_watch()
    h.sim.fault("calendar.events.list", 429, times=1, retry_after=1)
    ev = await invite(h)
    await _settle(h, ev, done=lambda: h.db.instance(ev.id) is not None)

    lists = h.sim.calls_for("calendar.events.list")
    assert len(lists) >= 2, "429 was not retried" + explain(h, ev)
    assert lists[0].status == 429
    assert _respects_retry_after(lists[0], lists[1], 1.0), "Retry-After not honoured"
    assert h.state(ev) == "SCHEDULED", explain(h, ev)
    assert all(j["status"] != "FAILED" for j in h.db.jobs())
    assert len([c for c in h.sim.calls_for("calendar.events.patch") if c.status == 200]) == 1


async def test_meet_entries_429_then_success(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.sim.fault("meet.entries.list", 429, times=2, retry_after=1)
    await to_summary(h, ev, standard_lines("RL"))
    await _settle(h, ev, done=lambda: h.state(ev) == "PENDING_REVIEW")
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    calls = h.sim.calls_for("meet.entries.list")
    assert [c.status for c in calls[:3]] == [429, 429, 200], [c.status for c in calls]
    assert _respects_retry_after(calls[0], calls[1], 1.0)
    assert h.ai.call_count == 1


async def test_gmail_429_retried_single_email(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    h.sim.fault("gmail.messages.send", 429, times=1, retry_after=2,
                message="User-rate limit exceeded. Retry after 2s")
    await approve_and_deliver(h, ev)
    await _settle(h, ev, done=lambda: h.state(ev) == "COMPLETED")
    sends = h.sim.calls_for("gmail.messages.send")
    assert sends[0].status == 429 and sends[-1].status == 200, [c.status for c in sends]
    assert _respects_retry_after(sends[0], sends[1], 2.0)
    assert len(h.sim.sent_emails) == 1
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    _ = timedelta
