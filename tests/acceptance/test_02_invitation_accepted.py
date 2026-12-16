"""Scenario 2 — an authorized invitation is accepted.

Acceptance criteria:
* exactly one Calendar PATCH on the event, with ``sendUpdates=none`` (no e-mail to guests);
* the PATCH changes ONLY the bot's own ``responseStatus`` (no title/time/description/other
  attendee changes; the attendee list is preserved — Calendar replaces arrays wholesale);
* the bot's response in Google becomes ``accepted``; acceptance is audited;
* re-processing the same event version never PATCHes again.
"""

from __future__ import annotations

from .support.flows import explain, invite
from .support.people import ATTENDEE_1, ATTENDEE_2, BOT, ORGANIZER


async def test_accept_patches_only_bot_response_without_notifying_guests(make_harness):
    h = await make_harness("PILOT")
    before = {a.email: a.response_status for a in []}
    ev = await invite(h, attendees=[ATTENDEE_1, ATTENDEE_2])
    before = {a.email: (a.response_status, a.display_name, a.optional)
              for a in ev.attendees if a.email != BOT}

    patches = h.sim.calls_for("calendar.events.patch")
    assert len(patches) == 1, f"expected exactly one PATCH, got {len(patches)}" + explain(h, ev)
    p = patches[0]
    assert p.status == 200, f"PATCH rejected by Google ({p.status}): body={p.body}"
    assert p.path.endswith(f"/events/{ev.id}")
    assert p.params.get("sendUpdates") == ["none"], f"sendUpdates must be none: {p.params}"
    assert p.params.get("sendNotifications") in (None, ["false"])

    body = p.body
    assert isinstance(body, dict)
    assert set(body) <= {"attendees", "attendeesOmitted"}, \
        f"PATCH must only touch attendees, got keys {sorted(body)}"
    if not body.get("attendeesOmitted"):
        sent = {a["email"].lower(): a for a in body["attendees"]}
        assert set(sent) == {a.email.lower() for a in ev.attendees}, \
            "PATCH attendee list must preserve every guest (arrays are replaced)"
        for email, (status, _dn, _opt) in before.items():
            assert sent[email.lower()].get("responseStatus", status) == status, \
                f"PATCH changed {email}'s response"
    else:
        assert [a["email"].lower() for a in body["attendees"]] == [BOT]

    assert h.sim.bot_response(ev) == "accepted"
    after = {a.email: (a.response_status, a.display_name, a.optional)
             for a in ev.attendees if a.email != BOT}
    assert after == before, "other attendees were modified"
    assert ev.summary and ev.organizer_email == ORGANIZER
    assert h.db.audit("INVITATION_ACCEPTED"), "acceptance not audited"

    # replay: same event version again -> no new PATCH
    await h.sync_calendar()
    await h.reconcile()
    assert len(h.sim.calls_for("calendar.events.patch")) == 1


async def test_no_patch_when_auto_accept_disabled(make_harness):
    h = await make_harness("PILOT", auto_accept_invitations=False)
    ev = await invite(h)
    assert h.sim.calls_for("calendar.events.patch") == []
    assert h.sim.bot_response(ev) == "needsAction"
    assert h.state(ev) in ("SCHEDULED", "INVITED"), explain(h, ev)
