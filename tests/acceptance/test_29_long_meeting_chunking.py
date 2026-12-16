"""Scenario 29 — a long meeting exceeds the AI context window.

Acceptance criteria:
* all transcript entries are retrieved (Meet pagination followed);
* the transcript is split: more than one AI call, each request within the input budget
  (``ai_max_input_tokens``), together covering the first and the last segment;
* the final result is ONE valid summary (chunk/merge path), persisted.
"""

from __future__ import annotations

from .support.flows import explain, invite
from .support.people import ATTENDEE_1, ATTENDEE_2, ORGANIZER

N = 320


def _long_lines():
    speakers = [ORGANIZER, ATTENDEE_1, ATTENDEE_2]
    lines = []
    for i in range(1, N + 1):
        text = (f"Point {i}: we reviewed caseload metric {i} and discussed scheduling options "
                f"for the synthetic clinic in detail.")
        if i == 1:
            text = "CANARY-FIRST " + text
        if i == N:
            text = "CANARY-LAST I will compile the final report. " + text
        lines.append((speakers[i % 3], text))
    return lines


async def test_long_transcript_is_chunked_and_summarized(make_harness):
    h = await make_harness("PILOT", ai_max_input_tokens=3000, ai_chunk_tokens=1200)
    ev = await invite(h, duration=180)
    await h.run_meeting(ev, _long_lines())
    await h.advance(minutes=5)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)

    pages = h.sim.calls_for("meet.entries.list")
    assert len(pages) >= N // 100, "transcript pagination not followed"
    assert h.ai.call_count > 1, "long transcript was not chunked"
    for req in h.ai.calls:
        tokens = h.ai.count_tokens(req.user_content) + h.ai.count_tokens(req.system_prompt)
        assert tokens <= h.settings.ai_max_input_tokens, \
            f"AI request of ~{tokens} tokens exceeds budget {h.settings.ai_max_input_tokens}"
    joined = "\n".join(h.ai.contents())
    assert "CANARY-FIRST" in joined and "CANARY-LAST" in joined, "segments lost while chunking"
    sums = h.db.summaries()
    assert len(sums) == 1
    assert sums[0]["analysis"]["executive_summary"]
