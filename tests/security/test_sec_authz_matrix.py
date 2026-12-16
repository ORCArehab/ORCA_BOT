"""Per-meeting authorization matrix regression (check_meeting_access)."""

from __future__ import annotations

import pytest
from sec_helpers import (
    ADMIN_USER,
    ATTENDEE,
    BOT,
    EXTERNAL,
    HR_USER,
    INACTIVE_USER,
    IT_USER,
    ORGANIZER,
    OTHER_EMPLOYEE,
    Grants,
    PolicyFactory,
    attendee,
    default_attendees,
    make_instance,
)

from app.domain.enums import MeetingPermission as P
from app.domain.enums import Role
from app.domain.enums import Sensitivity as S
from app.domain.models import DirectoryUser, Principal
from app.permissions.directory import MockDirectory

ROLES = {
    ORGANIZER: {Role.EMPLOYEE},
    ATTENDEE: {Role.EMPLOYEE, Role.PROVIDER},
    OTHER_EMPLOYEE: {Role.EMPLOYEE, Role.SCRIBE},
    HR_USER: {Role.EMPLOYEE, Role.HR},
    ADMIN_USER: {Role.EMPLOYEE, Role.ADMIN},
    IT_USER: {Role.EMPLOYEE, Role.IT},
    INACTIVE_USER: {Role.EMPLOYEE},
    EXTERNAL: set(),
    BOT: set(),
}

ALL_PERMS = (P.VIEW_SUMMARY, P.APPROVE_SUMMARY, P.VIEW_TRANSCRIPT, P.MANAGE)
ALL_SENS = (S.STANDARD, S.CONFIDENTIAL, S.HR, S.CLINICAL)


def expected(who: str, sens: S, perm: P) -> bool:
    if who in (EXTERNAL, BOT, INACTIVE_USER):
        return False
    if who == ORGANIZER:
        return True
    if perm == P.MANAGE:
        return who in (ADMIN_USER, IT_USER)
    if perm == P.VIEW_TRANSCRIPT:
        return False
    if sens in (S.HR, S.CLINICAL):
        return False
    if perm == P.VIEW_SUMMARY:
        return who == ATTENDEE or (who == ADMIN_USER and sens == S.STANDARD)
    if perm == P.APPROVE_SUMMARY:
        return who == ADMIN_USER and sens == S.STANDARD
    return False


CASES = [
    (who, sens, perm)
    for who in ROLES
    for sens in ALL_SENS
    for perm in ALL_PERMS
]


@pytest.mark.parametrize(("who", "sens", "perm"), CASES)
async def test_authorization_matrix(make_policy: PolicyFactory, who: str, sens: S, perm: P
                                    ) -> None:
    policy = make_policy()
    instance = make_instance(sensitivity=sens)
    # inactive user is also a calendar participant: participation must not override directory
    participants = default_attendees(extra=[INACTIVE_USER, EXTERNAL])
    principal = Principal(email=who, roles=frozenset(ROLES[who]))
    decision = await policy.check_meeting_access(principal, instance, participants, perm)
    assert decision.allowed is expected(who, sens, perm), (who, sens, perm, decision.reason)


@pytest.mark.parametrize("sens", [S.HR, S.CLINICAL])
async def test_hr_meeting_unauthorized_employee_denied(make_policy: PolicyFactory, sens: S
                                                       ) -> None:
    policy = make_policy()
    instance = make_instance(sensitivity=sens)
    # Even an internal *attendee* cannot view an HR/CLINICAL summary without a grant.
    for email, roles in ((ATTENDEE, {Role.EMPLOYEE}), (OTHER_EMPLOYEE, {Role.EMPLOYEE}),
                         (HR_USER, {Role.HR}), (ADMIN_USER, {Role.ADMIN}),
                         (IT_USER, {Role.IT})):
        d = await policy.check_meeting_access(
            Principal(email=email, roles=frozenset(roles)), instance,
            default_attendees(extra=[HR_USER, ADMIN_USER, IT_USER]), P.VIEW_SUMMARY,
        )
        assert not d.allowed, email


async def test_hr_role_does_not_see_every_hr_meeting(make_policy: PolicyFactory) -> None:
    policy = make_policy()
    d = await policy.check_meeting_access(
        Principal(email=HR_USER, roles=frozenset({Role.HR})),
        make_instance(sensitivity=S.HR), default_attendees(), P.VIEW_SUMMARY,
    )
    assert not d.allowed


async def test_explicit_grant_allows_hr_meeting(make_policy: PolicyFactory, grants: Grants
                                                ) -> None:
    policy = make_policy()
    instance = make_instance(sensitivity=S.HR)
    grants.grant(instance.id, HR_USER, P.VIEW_SUMMARY)
    hr = Principal(email=HR_USER, roles=frozenset({Role.HR}))
    assert (await policy.check_meeting_access(hr, instance, (), P.VIEW_SUMMARY)).allowed
    # a grant is permission-specific
    assert not (await policy.check_meeting_access(hr, instance, (), P.VIEW_TRANSCRIPT)).allowed


async def test_admin_manage_but_not_hr_content(make_policy: PolicyFactory, grants: Grants
                                               ) -> None:
    policy = make_policy()
    instance = make_instance(sensitivity=S.CLINICAL)
    admin = Principal(email=ADMIN_USER, roles=frozenset({Role.ADMIN}))
    assert (await policy.check_meeting_access(admin, instance, (), P.MANAGE)).allowed
    assert not (await policy.check_meeting_access(admin, instance, (), P.VIEW_SUMMARY)).allowed
    grants.grant(instance.id, ADMIN_USER, P.VIEW_SUMMARY)
    assert (await policy.check_meeting_access(admin, instance, (), P.VIEW_SUMMARY)).allowed


async def test_participant_loses_access_when_directory_inactive(
    make_policy: PolicyFactory, directory: MockDirectory
) -> None:
    policy = make_policy()
    instance = make_instance()
    p = Principal(email=ATTENDEE, roles=frozenset({Role.EMPLOYEE}))
    assert (await policy.check_meeting_access(p, instance, default_attendees(),
                                              P.VIEW_SUMMARY)).allowed
    directory.set_active(ATTENDEE, False)
    d = await policy.check_meeting_access(p, instance, default_attendees(), P.VIEW_SUMMARY)
    assert not d.allowed
    assert d.code == "INACTIVE"


async def test_inactive_organizer_denied(make_policy: PolicyFactory, directory: MockDirectory
                                         ) -> None:
    policy = make_policy()
    directory.set_active(ORGANIZER, False)
    d = await policy.check_meeting_access(
        Principal(email=ORGANIZER), make_instance(), default_attendees(), P.VIEW_SUMMARY)
    assert not d.allowed


async def test_explicit_grant_ignored_for_external_and_inactive(
    make_policy: PolicyFactory, grants: Grants
) -> None:
    policy = make_policy()
    instance = make_instance()
    grants.grant(instance.id, EXTERNAL, P.VIEW_SUMMARY)
    grants.grant(instance.id, INACTIVE_USER, P.VIEW_SUMMARY)
    for email in (EXTERNAL, INACTIVE_USER):
        d = await policy.check_meeting_access(Principal(email=email), instance, (),
                                              P.VIEW_SUMMARY)
        assert not d.allowed


async def test_non_attendee_denied_and_case_insensitive(make_policy: PolicyFactory) -> None:
    policy = make_policy()
    instance = make_instance()
    d = await policy.check_meeting_access(Principal(email=OTHER_EMPLOYEE), instance,
                                          default_attendees(), P.VIEW_SUMMARY)
    assert not d.allowed
    d = await policy.check_meeting_access(Principal(email=ATTENDEE.upper()), instance,
                                          default_attendees(), P.VIEW_SUMMARY)
    assert d.allowed


async def test_lookalike_principal_is_not_organizer(make_policy: PolicyFactory) -> None:
    policy = make_policy()
    instance = make_instance()
    for spoof in ("alex.rivera@orcarehab.com.evil.com", "alex.rivera@orcarehab.co",
                  "alex.rivera@sub.orcarehab.com"):
        d = await policy.check_meeting_access(Principal(email=spoof), instance,
                                              (attendee(spoof),), P.VIEW_SUMMARY)
        assert not d.allowed, spoof


async def test_resource_attendee_not_a_viewer(make_policy: PolicyFactory) -> None:
    policy = make_policy()
    room = "room-1@orcarehab.com"
    d = await policy.check_meeting_access(
        Principal(email=room), make_instance(), (attendee(room, resource=True),),
        P.VIEW_SUMMARY)
    assert not d.allowed


async def test_deleted_meeting_denied(make_policy: PolicyFactory) -> None:
    policy = make_policy()
    d = await policy.check_meeting_access(Principal(email=ORGANIZER),
                                          make_instance(deleted=True), (), P.VIEW_SUMMARY)
    assert not d.allowed


async def test_unknown_principal_strict_in_deployed_envs(make_policy: PolicyFactory,
                                                         grants: Grants) -> None:
    """F10: outside local/test, users unknown to the directory get no role/grant access,
    but the organizer and calendar-participant paths still work."""
    from sec_helpers import make_settings

    from app.domain.enums import Environment, OperatingMode

    settings = make_settings(environment=Environment.STAGING, mode=OperatingMode.PREVIEW)
    policy = make_policy(settings)
    instance = make_instance(organizer="new.organizer@orcarehab.com")
    unknown_admin = Principal(email="unknown.admin@orcarehab.com",
                              roles=frozenset({Role.ADMIN, Role.IT}))
    grants.grant(instance.id, "unknown.admin@orcarehab.com", P.VIEW_SUMMARY)
    for perm in (P.MANAGE, P.VIEW_SUMMARY, P.APPROVE_SUMMARY):
        assert not (await policy.check_meeting_access(unknown_admin, instance, (), perm)).allowed
    organizer = Principal(email="new.organizer@orcarehab.com")
    assert (await policy.check_meeting_access(organizer, instance, (), P.VIEW_SUMMARY)).allowed
    attendee_p = Principal(email="new.attendee@orcarehab.com")
    assert (await policy.check_meeting_access(
        attendee_p, instance, (attendee("new.attendee@orcarehab.com"),), P.VIEW_SUMMARY)).allowed
    # local/test keeps the permissive behaviour (synthetic directory is authoritative there)
    lenient = make_policy()
    assert (await lenient.check_meeting_access(unknown_admin, instance, (), P.MANAGE)).allowed


async def test_build_security_directory_override() -> None:
    import httpx
    from sec_helpers import NOW, make_settings

    from app.core.clock import FrozenClock
    from app.security.factory import build_security

    custom = MockDirectory(users=[])
    async with httpx.AsyncClient() as http:
        bundle = build_security(make_settings(), uow_factory=None, clock=FrozenClock(NOW),
                                http=http, directory=custom)
    assert bundle.directory is custom
    # the policy consults the same directory: an unknown-to-custom synthetic user is not
    # treated as inactive, and deactivation in `custom` is honoured
    custom.add_user(DirectoryUserFactory.make(ORGANIZER))
    custom.set_active(ORGANIZER, False)
    d = await bundle.policy.check_meeting_access(Principal(email=ORGANIZER), make_instance(),
                                                 (), P.VIEW_SUMMARY)
    assert not d.allowed


class DirectoryUserFactory:
    @staticmethod
    def make(email: str) -> "DirectoryUser":  # noqa: UP037
        return DirectoryUser(email=email)
