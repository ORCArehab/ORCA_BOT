"""Scenario 21 — Gmail succeeds but Google Chat fails.

Acceptance criteria:
* the e-mail is sent once and recorded SENT; the Chat delivery is recorded as failed and the
  meeting is not COMPLETED while a delivery is outstanding;
* the retry re-sends ONLY Chat (e-mail count stays 1);
* Chat messages.create carries a deterministic ``requestId`` (same on every attempt) so a
  duplicate create is idempotent at Google; exactly one Chat message results;
* once Chat succeeds the meeting is COMPLETED.
"""

from __future__ import annotations

from .support.flows import approve_and_deliver, explain, invite, to_summary
from .support.people import ATTENDEE_1, CHAT_SPACE, ORGANIZER


async def test_retry_sends_only_the_failed_chat_delivery(make_harness):
    h = await make_harness("PILOT", chat_space_allowlist=[CHAT_SPACE],
                           chat_opt_in=True)
    h.sim.chat_spaces[CHAT_SPACE] = [ORGANIZER]  # organizer-only policy: all members authorized
    ev = await invite(h, attendees=[ATTENDEE_1])
    await to_summary(h, ev)
    h.sim.fault("chat.messages.create", 503, times=None, message="The service is unavailable.")
    await approve_and_deliver(h, ev)

    attempts = h.sim.calls_for("chat.messages.create")
    assert attempts, "no Chat delivery attempted (CHAT channel expected for the allowlisted " \
                     "space)" + explain(h, ev)
    assert len(h.sim.sent_emails) == 1
    rows = {d["channel"]: d for d in h.db.deliveries(h.inst(ev)["id"])
            if d["kind"] == "SUMMARY"}
    assert rows["EMAIL"]["status"] == "SENT"
    assert rows["CHAT"]["status"] in ("FAILED", "PENDING"), rows["CHAT"]
    assert h.state(ev) != "COMPLETED"

    h.sim.clear_faults()
    for _ in range(12):
        if h.state(ev) == "COMPLETED":
            break
        await h.advance(minutes=15)
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert len(h.sim.sent_emails) == 1, "e-mail re-sent on Chat retry"
    assert len(h.sim.chat_posts) == 1
    rids = {c.params.get("requestId", [None])[-1] for c in h.sim.calls_for("chat.messages.create")}
    assert None not in rids and len(rids) == 1, f"requestId missing / not deterministic: {rids}"
    chat = [d for d in h.db.deliveries(h.inst(ev)["id"]) if d["channel"] == "CHAT"]
    assert [d["status"] for d in chat] == ["SENT"]
    assert chat[0]["attempts"] >= 2
