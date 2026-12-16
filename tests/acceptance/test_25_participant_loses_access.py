"""Scenario 25 — a participant loses access (offboarded: inactive in the directory).

Acceptance criteria:
* while active, the organizer can read the summary (200);
* after deactivation in the Directory, the same person is denied (401/403/404) and the
  denial is audited; no summary content leaks;
* an inactive attendee does not receive the recap even under an attendee-inclusive policy.
"""

from __future__ import annotations

from .support.flows import approve_and_deliver, explain, invite, to_summary
from .support.people import ATTENDEE_1, ATTENDEE_2, ORGANIZER


async def test_deactivated_user_is_denied(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    inst = h.inst(ev)
    path = f"/api/v1/meetings/{inst['id']}/summary"
    r = await h.api("GET", path, user=ORGANIZER, roles=["EMPLOYEE"])
    assert r.status_code == 200, r.text

    h.directory.deactivate(ORGANIZER)
    r = await h.api("GET", path, user=ORGANIZER, roles=["EMPLOYEE"])
    assert r.status_code in (401, 403, 404), f"inactive user still reads summary: {r.status_code}"
    assert "SUMMARY-MARKER" not in r.text
    assert any(a["actor"] == ORGANIZER for a in h.db.audit("ACCESS_DENIED")) or \
        r.status_code == 401


async def test_inactive_attendee_gets_no_recap(make_harness):
    h = await make_harness("PILOT", recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES")
    ev = await invite(h, attendees=[ATTENDEE_1, ATTENDEE_2])
    await to_summary(h, ev)
    h.directory.deactivate(ATTENDEE_2)
    await approve_and_deliver(h, ev)
    recipients = {r for m in h.sim.sent_emails for r in m.all_recipients}
    assert ORGANIZER in recipients, explain(h, ev)
    assert ATTENDEE_2 not in recipients, "deactivated attendee received the recap"


async def test_unknown_principal_gets_no_role_access_when_strict(make_harness):
    """F10 regression (deployed-environment semantics): a principal unknown to the directory
    gets neither role-based nor explicit-grant access, even if it claims ADMIN."""
    from app.permissions.policy import DefaultMeetingPolicy

    from .support.doubles import SimDirectory
    from .support.harness import make_settings

    settings = make_settings("PILOT")
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    policy = DefaultMeetingPolicy(settings, SimDirectory(), uow_factory=h.container.uow_factory,
                                  strict_unknown_principals=True)
    from app.domain.models import Principal, Role
    ghost = Principal(email="ghost.admin@orcarehab.com", roles=frozenset({Role.ADMIN}))
    inst = h.inst(ev)
    async with h.container.uow_factory() as uow:
        instance = await uow.meetings.get_instance(inst["id"])
        assert instance is not None
        participants = await uow.meetings.list_participants(inst["id"])
    from app.domain.enums import MeetingPermission
    for perm in MeetingPermission:
        d = await policy.check_meeting_access(ghost, instance, participants, perm)
        assert not d.allowed, f"unknown principal granted {perm}: {d}"
