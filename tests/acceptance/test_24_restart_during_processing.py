"""Scenario 24 — the Cloud Run instance dies in the middle of processing.

Simulated by raising a BaseException (``SimulatedCrash``) inside the AI call / the Gmail
call, which no ``except Exception`` handler can swallow — like SIGKILL, work just stops and the
job row keeps its lease. Acceptance criteria:
* while the dead worker's lease is valid, no other worker runs the job (no duplicate work);
* after the lease expires, reconciliation re-claims and completes it: exactly ONE summary;
* e-mail crash AFTER Gmail accepted the message: the e-mail is NOT sent again (at-most-once
  for e-mail — Gmail has no idempotency key; ARCHITECTURE §6) and the delivery is left for
  operator review rather than blindly resent.
"""

from __future__ import annotations

import pytest

from .simulator.workspace import SimulatedCrash
from .support.ai import grounded_analysis
from .support.flows import explain, invite, standard_lines


def _crash_once():
    state = {"n": 0}

    def _b(request, schema):
        state["n"] += 1
        if state["n"] == 1:
            raise SimulatedCrash("instance terminated during AI call")
        return grounded_analysis(request, schema)

    return _b


async def test_crash_during_analysis_is_recovered_without_duplicates(make_harness):
    h = await make_harness("PILOT", job_lease_seconds=300)
    h.ai.default = _crash_once()
    ev = await invite(h)
    with pytest.raises(SimulatedCrash):
        await h.run_meeting(ev, standard_lines("CRASH"))
    assert h.db.summaries() == []
    running = [j for j in h.db.jobs("ANALYZE_MEETING") if j["status"] == "RUNNING"]
    assert running, "the crashed job should still hold its lease" + explain(h, ev)

    await h.restart()  # new instance; old one is gone
    await h.reconcile()
    assert h.ai.call_count == 1, "job re-run while the dead worker's lease was still valid"

    await h.advance(seconds=h.settings.job_lease_seconds + 60)
    for _ in range(6):
        if h.state(ev) == "PENDING_REVIEW":
            break
        await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert len(h.db.summaries()) == 1
    assert h.ai.completed == 1


async def _crash_after_gmail_accepts(h):
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("MAILCRASH"))
    await h.advance(minutes=1)
    h.sim.fault("gmail.messages.send", after_success=True, times=1,
                crash=SimulatedCrash("instance terminated after Gmail accepted"))
    inst = h.inst(ev)
    r = await h.approve(inst["id"], drain=False)
    assert r.status_code in (200, 202)
    with pytest.raises(SimulatedCrash):
        await h.drain()
    assert len(h.sim.sent_emails) == 1
    await h.restart()  # the instance that sent the e-mail is gone
    for _ in range(8):
        await h.advance(minutes=10)
    return ev


async def test_crash_after_email_accepted_never_double_sends(make_harness):
    h = await make_harness("PILOT", job_lease_seconds=300)
    ev = await _crash_after_gmail_accepts(h)
    recaps = [m for m in h.sim.sent_emails if "SUMMARY-MARKER" in m.text + m.html]
    assert len(recaps) == 1, \
        "summary e-mail sent twice after a crash (at-most-once broken)" + explain(h, ev)
    email = [d for d in h.db.deliveries() if d["channel"] == "EMAIL" and d["kind"] == "SUMMARY"]
    assert len(email) == 1
    assert email[0]["status"] in ("SENDING", "SENT", "ABANDONED"), explain(h, ev)


@pytest.mark.xfail(strict=True, reason=(
    "Impossible guarantee: Gmail users.messages.send has no idempotency key, so after a crash "
    "between Gmail accepting the message and the DB commit the system cannot know whether the "
    "e-mail went out. ORCA chooses at-most-once (flag for operator review), so an automatic "
    "'exactly once AND recorded SENT' outcome cannot be achieved."))
async def test_crash_after_email_accepted_exactly_once_recorded_sent(make_harness):
    h = await make_harness("PILOT", job_lease_seconds=300)
    ev = await _crash_after_gmail_accepts(h)
    email = [d for d in h.db.deliveries() if d["channel"] == "EMAIL" and d["kind"] == "SUMMARY"]
    assert len([m for m in h.sim.sent_emails if "SUMMARY-MARKER" in m.text + m.html]) == 1
    assert email[0]["status"] == "SENT"
    assert h.state(ev) == "COMPLETED"


async def test_unconfirmed_delivery_does_not_raise_false_failure_notice(make_harness):
    """F7 regression: a recap that Gmail accepted before the crash must not be followed by a
    misleading PROCESSING_FAILED notice, nor by endless DISTRIBUTE retries."""
    h = await make_harness("PILOT", job_lease_seconds=300)
    ev = await _crash_after_gmail_accepts(h)
    await h.advance(hours=6)
    notices = [d for d in h.db.deliveries() if d["kind"] == "PROCESSING_FAILED"]
    assert notices == [], f"false failure notice: {notices}" + explain(h, ev)
    assert len(h.sim.sent_emails) == 1, [m.subject for m in h.sim.sent_emails]
    distribute = h.db.jobs("DISTRIBUTE_SUMMARY")
    assert sum(j["attempts"] for j in distribute) <= 3, distribute
