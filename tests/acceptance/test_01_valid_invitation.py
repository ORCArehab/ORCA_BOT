"""Scenario 1 — a valid internal invitation is received.

Acceptance criteria:
* the bot discovers the event through Calendar push + incremental sync (singleEvents=true);
* exactly one meeting instance is registered (organizer, times, Meet space, synthetic flag,
  participants with organizer/bot/internal flags) and reaches SCHEDULED;
* a Workspace Events subscription is created for THAT Meet space with exactly the two event
  types invitees may receive, delivered to the configured Pub/Sub topic;
* the invitation is audited; nothing is analysed or sent; re-syncing creates no duplicates.
"""

from __future__ import annotations

from .simulator.workspace import MEET_STARTED, MEET_TRANSCRIPT_GENERATED
from .support.flows import explain, invite
from .support.people import ATTENDEE_1, ATTENDEE_2, BOT, ORGANIZER


async def test_valid_internal_invitation_is_registered_and_scheduled(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)

    inst = h.db.instance(ev.id)
    assert inst is not None, "invitation was not registered" + explain(h, ev)
    assert inst["state"] == "SCHEDULED", explain(h, ev)
    assert inst["organizer_email"] == ORGANIZER
    assert inst["is_synthetic"] is True
    assert inst["start_time"] == ev.start and inst["end_time"] == ev.end
    space = h.sim.ensure_space(ev.meeting_code)
    assert inst["meet_space_name"] == space.name, "Meet space not resolved via spaces.get"
    assert inst["meeting_code"] in (None, ev.meeting_code)

    parts = {p["email"]: p for p in h.db.participants(inst["id"])}
    assert {ORGANIZER, ATTENDEE_1, ATTENDEE_2} <= set(parts)
    assert parts[ORGANIZER]["is_organizer"] is True
    assert parts[ATTENDEE_1]["is_internal"] is True
    if BOT in parts:
        assert parts[BOT]["is_bot"] is True

    # Calendar sync used expanded instances
    lists = h.sim.calls_for("calendar.events.list")
    assert lists, "events.list never called"
    assert all(c.params.get("singleEvents") == ["true"] for c in lists), \
        "calendar sync must use singleEvents=true (recurring instances)"

    # Workspace Events subscription for the space (invitee-allowed types only)
    subs = [s for s in h.sim.subscriptions.values() if s["state"] == "ACTIVE"]
    assert len(subs) == 1, f"expected one Meet subscription, got {subs}" + explain(h, ev)
    sub = subs[0]
    assert sub["targetResource"] == f"//meet.googleapis.com/{space.name}"
    assert set(sub["eventTypes"]) == {MEET_STARTED, MEET_TRANSCRIPT_GENERATED}
    assert sub["notificationEndpoint"]["pubsubTopic"] == h.settings.workspace_events_topic
    db_subs = h.db.subscriptions("MEET_EVENTS")
    assert any(s["external_id"] == sub["name"] for s in db_subs), db_subs

    assert h.db.audit("INVITATION_RECEIVED"), "invitation not audited"
    assert h.ai.call_count == 0
    assert h.gmail_sends() == 0 and h.chat_posts() == 0


async def test_resync_creates_no_duplicates(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await h.sync_calendar()
    await h.sync_calendar()
    await h.reconcile()

    assert len([i for i in h.db.instances() if i["calendar_event_id"] == ev.id]) == 1
    assert len([s for s in h.sim.subscriptions.values() if s["state"] == "ACTIVE"]) == 1
    ok_creates = [c for c in h.sim.calls_for("events.subscriptions.create") if c.status == 200]
    assert len(ok_creates) == 1, "subscription must be created once per space"
    ok_patches = [c for c in h.sim.calls_for("calendar.events.patch") if c.status == 200]
    assert len(ok_patches) <= 1, "invitation must be accepted at most once"
