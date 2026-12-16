"""Extra — Calendar sync + subscription lifecycle resilience.

* stale sync token (HTTP 410 fullSyncRequired) -> full re-sync; new events processed, no
  duplicates of known ones;
* paginated events.list (nextPageToken) -> every event processed;
* push for an unknown channel id -> ignored (no sync job);
* Workspace Events subscription that already exists at Google (409 ALREADY_EXISTS, e.g. the
  DB row was lost) -> adopted, not retried forever;
* renewal: Meet subscriptions extended (subscriptions.patch) and the Calendar watch channel
  renewed before expiry (new watch; old channel stopped);
* the bot removed from the guest list -> meeting CANCELLED (event disappears from its calendar).
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite


async def test_stale_sync_token_triggers_full_sync(make_harness):
    h = await make_harness("PILOT")
    ev1 = await invite(h)
    h.sim.invalidate_sync_tokens()
    ev2 = await invite(h, summary="Second (synthetic)")
    assert any(c.status == 410 for c in h.sim.calls_for("calendar.events.list")), \
        "simulator did not exercise the 410 path"
    assert h.state(ev2) == "SCHEDULED", explain(h, ev2)
    assert len([i for i in h.db.instances() if i["calendar_event_id"] == ev1.id]) == 1
    assert len([c for c in h.sim.calls_for("calendar.events.patch") if c.status == 200]) == 2


async def test_paginated_sync_processes_every_event(make_harness):
    h = await make_harness("PILOT")
    h.sim.calendar_page_size = 2
    evs = [await invite(h, sync=False, summary=f"Paged {i} (synthetic)",
                        start_in_minutes=60 + i) for i in range(5)]
    await h.sync_calendar()
    assert any(c.params.get("pageToken") for c in h.sim.calls_for("calendar.events.list")), \
        "nextPageToken not followed"
    for ev in evs:
        assert h.state(ev) == "SCHEDULED", explain(h, ev)


async def test_unknown_channel_push_ignored(make_harness):
    h = await make_harness("PILOT")
    await invite(h)
    fake = {"id": "unknown-channel", "resourceId": "x", "resourceUri": "y",
            "expiration": str(int((h.clock.now() + timedelta(days=1)).timestamp() * 1000)),
            "token": "sim-channel-token-0b9f4c"}
    before = len(h.db.jobs("CALENDAR_SYNC"))
    r = await h.calendar_push(channel=fake, drain=False)
    assert r.status_code in (200, 202, 204, 401, 403, 404)
    assert len(h.db.jobs("CALENDAR_SYNC")) == before


async def test_existing_subscription_is_adopted(make_harness):
    h = await make_harness("PILOT")
    ev = h.sim.add_event(summary="Pre-subscribed (synthetic)", organizer="alex.rivera@orcarehab"
                         ".com", attendees=[], start=h.clock.now() + timedelta(hours=1))
    space = h.sim.ensure_space(ev.meeting_code)
    h.sim.subscriptions["subscriptions/simsub-preexisting"] = {
        "name": "subscriptions/simsub-preexisting", "uid": "u",
        "targetResource": f"//meet.googleapis.com/{space.name}",
        "eventTypes": ["google.workspace.meet.conference.v2.started",
                       "google.workspace.meet.transcript.v2.fileGenerated"],
        "notificationEndpoint": {"pubsubTopic": h.settings.workspace_events_topic},
        "state": "ACTIVE", "expireTime": "2099-01-01T00:00:00Z"}
    await h.sync_calendar()
    await h.advance(minutes=30)
    creates = h.sim.calls_for("events.subscriptions.create")
    assert creates and creates[0].status == 409
    assert len(creates) <= 3, f"409 retried {len(creates)} times"
    subs = h.db.subscriptions("MEET_EVENTS")
    assert any(s["external_id"] == "subscriptions/simsub-preexisting" for s in subs), \
        f"existing subscription not adopted: {subs}" + explain(h, ev)


async def test_subscriptions_and_watch_are_renewed(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, start_in_minutes=60 * 24 * 9)  # meeting in 9 days
    first_channel = h.active_channel()
    assert first_channel is not None
    sub = next(iter(h.sim.subscriptions.values()))
    old_expiry = sub["expireTime"]
    for _ in range(7):
        h.clock.advance(days=1)
        r = await h.internal("/internal/scheduler/renew-subscriptions")
        assert r.status_code < 300, r.text
        await h.drain()
    assert h.sim.calls_for("events.subscriptions.patch"), "Meet subscription never renewed"
    assert sub["expireTime"] > old_expiry
    assert sub["state"] == "ACTIVE"
    chan = h.active_channel()
    assert chan is not None and int(chan["expiration"]) > int(h.clock.now().timestamp() * 1000)
    if chan["id"] != first_channel["id"]:
        assert first_channel in h.sim.stopped_channels or not first_channel["active"] or \
            int(first_channel["expiration"]) < int(h.clock.now().timestamp() * 1000)
    assert h.state(ev) == "SCHEDULED"


async def test_bot_removed_from_event_cancels(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    h.sim.remove_bot(ev)
    await h.sync_calendar()
    assert h.state(ev) == "CANCELLED", explain(h, ev)
