"""Scenario 14 — the AI provider times out.

Acceptance criteria:
* the analyzer enforces ``ai_timeout_seconds`` even if the provider hangs (no worker stuck);
* a timeout is a retryable failure: no summary, no delivery; audit AI_ANALYSIS_FAILED; the
  job is retried with backoff and succeeds once the provider recovers -> exactly ONE summary;
* persistent timeouts end in a bounded number of AI calls (no unbounded spend) and a FAILED
  meeting (or permanently failed job) — never a delivered summary.
"""

from __future__ import annotations

import time

from .support.ai import hang, raise_
from .support.flows import explain, invite, standard_lines


def _only_failure_notices(h):
    """A PROCESSING_FAILED notice to the organizer is allowed; a summary is not."""
    from .support.people import ORGANIZER

    assert h.chat_posts() == 0
    for d in h.db.deliveries():
        assert d["kind"] != "SUMMARY", f"summary delivery after AI failure: {d}"
    for m in h.sim.sent_emails:
        assert m.all_recipients == [ORGANIZER]
        assert "SUMMARY-MARKER" not in m.text + m.html


def _ai_timeout():
    from app.core.exceptions import AITimeout

    return AITimeout("simulated provider timeout")


async def test_provider_timeout_is_retried_then_recovers(make_harness):
    h = await make_harness("PILOT", ai_max_retries=0, script=[raise_(_ai_timeout)])
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("TIMEOUT"))
    assert h.db.summaries() == []
    _only_failure_notices(h)
    for _ in range(12):
        if h.state(ev) == "PENDING_REVIEW":
            break
        await h.advance(minutes=10)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert len(h.db.summaries()) == 1
    assert h.ai.completed == 1
    assert h.gmail_sends() == 0  # still awaiting approval


async def test_hanging_provider_is_cut_off(make_harness):
    """Defense in depth: even if a provider ignores its own HTTP timeout, the analysis is
    bounded by ``ai_timeout_seconds`` so a worker (and its Cloud Tasks request) cannot hang."""
    h = await make_harness("PILOT", ai_timeout_seconds=0.3, ai_max_retries=0,
                           script=[hang(5)])
    ev = await invite(h)
    started = time.monotonic()
    await h.run_meeting(ev, standard_lines("HANG"))
    elapsed = time.monotonic() - started
    assert elapsed < 4, f"worker blocked {elapsed:.1f}s on a provider hanging 5s " \
                        f"(ai_timeout_seconds=0.3)"
    assert h.db.summaries() == []
    _only_failure_notices(h)


async def test_persistent_timeouts_are_bounded(make_harness):
    h = await make_harness("PILOT", ai_max_retries=1, job_max_attempts=3,
                           script=[raise_(_ai_timeout)] * 50)
    ev = await invite(h)
    await h.run_meeting(ev, standard_lines("TIMEOUT2"))
    for _ in range(12):
        await h.advance(hours=1)
    assert h.db.summaries() == []
    _only_failure_notices(h)
    bound = (h.settings.ai_max_retries + 1) * h.settings.job_max_attempts
    assert h.ai.call_count <= bound, f"{h.ai.call_count} AI calls > bound {bound}"
    jobs = h.db.jobs("ANALYZE_MEETING")
    assert all(j["status"] == "FAILED" for j in jobs), explain(h, ev)
    assert h.state(ev) == "FAILED", "meeting should surface as FAILED" + explain(h, ev)
    assert h.db.audit("AI_ANALYSIS_FAILED"), "permanent AI failure not audited"
