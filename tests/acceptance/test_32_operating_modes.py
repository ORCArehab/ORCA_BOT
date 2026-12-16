"""Extra — operating-mode guarantees end to end (ARCHITECTURE §5, app/domain/modes.py).

* MOCK: the app runs with in-process mocks and never calls Google.
* READ_ONLY: no Calendar modification (no accept), no AI, nothing sent; meeting stops at
  SKIPPED / MODE_DISABLED once the transcript is ready.
* PREVIEW: summary generated for review, never accepted/sent (deliveries suppressed).
* PILOT: only allowlisted organizers; recipients restricted to the pilot recipient allowlist;
  manual approval required, rejection stops delivery; ``delivery_enabled=false`` kill-switch.
"""

from __future__ import annotations

from .support.flows import approve_and_deliver, explain, invite, standard_lines, to_summary
from .support.people import ATTENDEE_1, ATTENDEE_2, NOT_ALLOWLISTED_ORGANIZER, ORGANIZER


async def test_mock_mode_smoke_never_calls_google(make_harness):
    h = await make_harness("MOCK")
    assert (await h.client.get("/healthz")).status_code == 200
    assert (await h.client.get("/readyz")).status_code == 200
    r = await h.internal("/internal/scheduler/renew-subscriptions")
    assert r.status_code < 300, r.text
    await h.reconcile()
    await h.advance(hours=1)
    assert h.sim.calls == [], f"MOCK mode called Google: {[c.op for c in h.sim.calls]}"
    assert h.sim.sent_emails == []


async def test_read_only_mode(make_harness):
    h = await make_harness("READ_ONLY")
    ev = await invite(h)
    assert h.sim.calls_for("calendar.events.patch") == [], "READ_ONLY modified the calendar"
    assert h.sim.bot_response(ev) == "needsAction"
    assert h.state(ev) in ("SCHEDULED", "INVITED"), explain(h, ev)
    await h.run_meeting(ev, standard_lines("READONLY"))
    await h.advance(minutes=30)
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "MODE_DISABLED"
    assert h.ai.call_count == 0
    assert h.db.summaries() == []
    assert h.sim.sent_emails == [] and h.sim.chat_posts == {}
    assert h.sim.calls_for("gmail.*") == [] and h.sim.calls_for("chat.messages.create") == []


async def test_preview_mode_summarizes_but_never_sends(make_harness):
    h = await make_harness("PREVIEW")
    ev = await invite(h)
    assert h.sim.calls_for("calendar.events.patch") == [], "PREVIEW modified the calendar"
    await to_summary(h, ev)
    assert h.state(ev) == "PENDING_REVIEW", explain(h, ev)
    assert h.ai.call_count == 1
    await approve_and_deliver(h, ev)
    await h.advance(hours=1)
    assert h.sim.calls_for("gmail.*") == [], "PREVIEW called Gmail"
    assert h.sim.calls_for("chat.messages.create") == []
    for d in h.db.deliveries():
        assert d["status"] == "SUPPRESSED", d
    assert h.state(ev) in ("COMPLETED", "DISTRIBUTING"), explain(h, ev)


async def test_pilot_organizer_allowlist(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, organizer=NOT_ALLOWLISTED_ORGANIZER)
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "NOT_IN_PILOT_ALLOWLIST"
    assert h.sim.calls_for("calendar.events.patch") == []
    assert h.sim.calls_for("events.subscriptions.create") == []
    assert h.sim.calls_for("meet.*") == []


async def test_pilot_recipient_allowlist_restricts_delivery(make_harness):
    h = await make_harness("PILOT", recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
                           pilot_recipient_allowlist=[ORGANIZER])
    ev = await invite(h, attendees=[ATTENDEE_1, ATTENDEE_2])
    await to_summary(h, ev)
    await approve_and_deliver(h, ev)
    recipients = {r for m in h.sim.sent_emails for r in m.all_recipients}
    assert recipients == {ORGANIZER}, recipients


async def test_manual_approval_and_rejection(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    await h.advance(hours=4)
    assert h.sim.calls_for("gmail.*") == [], "sent before approval"
    inst = h.inst(ev)
    r = await h.api("POST", f"/api/v1/meetings/{inst['id']}/summary/reject", user=ORGANIZER,
                    json={"reason": "not accurate"})
    assert r.status_code in (200, 202), r.text
    await h.advance(hours=1)
    assert h.state(ev) == "SKIPPED", explain(h, ev)
    assert h.db.summaries()[0]["status"] == "REJECTED"
    assert h.db.audit("SUMMARY_REJECTED")
    assert h.sim.calls_for("gmail.*") == []
    r = await h.approve(inst["id"])
    assert r.status_code in (403, 404, 409), "rejected summary could still be approved"
    assert h.sim.calls_for("gmail.*") == []


async def test_delivery_kill_switch(make_harness):
    h = await make_harness("PILOT", delivery_enabled=False)
    ev = await invite(h)
    await to_summary(h, ev)
    await approve_and_deliver(h, ev)
    await h.advance(hours=1)
    assert h.sim.calls_for("gmail.*") == [] and h.sim.calls_for("chat.messages.create") == []
    for d in h.db.deliveries():
        assert d["status"] == "SUPPRESSED", d
