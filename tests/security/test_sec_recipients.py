"""Recipient authorization: organizer-only default, never external, AI-provided recipients
ignored, HR/CLINICAL organizer-only, pilot allowlist, Chat space allowlist + membership."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import pytest
from sec_helpers import (
    ATTENDEE,
    BOT,
    EXTERNAL,
    INACTIVE_USER,
    NOW,
    ORGANIZER,
    OTHER_EMPLOYEE,
    PolicyFactory,
    default_attendees,
    make_settings,
)

from app.domain.enums import DeliveryChannel, OperatingMode, Sensitivity
from app.domain.models import MeetingContext, Recipient, RecipientDecision

SPACE = "spaces/AAAAsynthetic1"


def ctx(sensitivity: Sensitivity = Sensitivity.STANDARD) -> MeetingContext:
    return MeetingContext(
        meeting_instance_id=uuid.uuid4(), title="Synthetic sync", start=NOW, end=NOW,
        organizer_email=ORGANIZER,
        attendees=default_attendees(extra=[INACTIVE_USER, EXTERNAL]),
        sensitivity=sensitivity,
    )


def email(addr: str) -> Recipient:
    return Recipient(channel=DeliveryChannel.EMAIL, address=addr)


def chat(space: str) -> Recipient:
    return Recipient(channel=DeliveryChannel.CHAT, address=space)


def allowed(decisions: Sequence[RecipientDecision]) -> set[str]:
    return {d.recipient.address for d in decisions if d.allowed}


async def test_default_is_organizer_only(make_policy: PolicyFactory) -> None:
    decisions = await make_policy().authorize_recipients(
        ctx(), [email(ORGANIZER), email(ATTENDEE), email(EXTERNAL)])
    assert allowed(decisions) == {ORGANIZER}
    assert all(d.reason for d in decisions)


async def test_internal_attendees_when_configured(make_policy: PolicyFactory) -> None:
    policy = make_policy(make_settings(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES"))
    decisions = await policy.authorize_recipients(
        ctx(), [email(ORGANIZER), email(ATTENDEE), email(EXTERNAL), email(INACTIVE_USER),
                email(OTHER_EMPLOYEE), email(BOT)])
    # never external; inactive denied; non-participant denied; bot denied
    assert allowed(decisions) == {ORGANIZER, ATTENDEE}


async def test_ai_provided_recipients_ignored(make_policy: PolicyFactory) -> None:
    """Addresses an AI might inject (action-item assignees, 'send to' text) are not trusted:
    anything not in the trusted MeetingContext is denied."""
    policy = make_policy(make_settings(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES"))
    injected = ["ceo@orcarehab.com", "attacker@evil.com", "alex.rivera@orcarehab.com.evil.com",
                OTHER_EMPLOYEE]
    decisions = await policy.authorize_recipients(ctx(), [email(a) for a in injected])
    assert allowed(decisions) == set()


@pytest.mark.parametrize("sens", [Sensitivity.HR, Sensitivity.CLINICAL])
async def test_sensitive_meeting_organizer_only(make_policy: PolicyFactory, sens: Sensitivity
                                                ) -> None:
    policy = make_policy(make_settings(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
                                       chat_space_allowlist=SPACE))

    async def members(_: str) -> frozenset[str]:
        return frozenset({ORGANIZER})

    policy.attach_space_member_resolver(members)
    decisions = await policy.authorize_recipients(
        ctx(sens), [email(ORGANIZER), email(ATTENDEE), chat(SPACE)])
    assert allowed(decisions) == {ORGANIZER}


async def test_unknown_policy_value_fails_safe(make_policy: PolicyFactory) -> None:
    policy = make_policy(make_settings(recipient_policy="EVERYONE"))
    decisions = await policy.authorize_recipients(ctx(), [email(ORGANIZER), email(ATTENDEE)])
    assert allowed(decisions) == {ORGANIZER}


async def test_pilot_recipient_allowlist(make_policy: PolicyFactory) -> None:
    settings = make_settings(mode=OperatingMode.PILOT, pilot_organizer_allowlist=ORGANIZER,
                             pilot_recipient_allowlist=ATTENDEE,
                             recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES")
    decisions = await make_policy(settings).authorize_recipients(
        ctx(), [email(ORGANIZER), email(ATTENDEE)])
    assert allowed(decisions) == {ATTENDEE}


async def test_pilot_falls_back_to_organizer_allowlist(make_policy: PolicyFactory) -> None:
    settings = make_settings(mode=OperatingMode.PILOT, pilot_organizer_allowlist=ORGANIZER)
    decisions = await make_policy(settings).authorize_recipients(ctx(), [email(ORGANIZER)])
    assert allowed(decisions) == {ORGANIZER}


async def test_duplicates_denied(make_policy: PolicyFactory) -> None:
    decisions = await make_policy().authorize_recipients(
        ctx(), [email(ORGANIZER), email(ORGANIZER.upper())])
    assert [d.allowed for d in decisions] == [True, False]


async def test_chat_space_must_be_allowlisted(make_policy: PolicyFactory) -> None:
    async def members(_: str) -> frozenset[str]:
        return frozenset({ORGANIZER})

    policy = make_policy(make_settings(chat_space_allowlist=SPACE))
    policy.attach_space_member_resolver(members)
    decisions = await policy.authorize_recipients(
        ctx(), [chat(SPACE), chat("spaces/NOTALLOWED"), chat("users/123")])
    assert allowed(decisions) == {SPACE}


async def test_chat_space_without_membership_resolver_denied(make_policy: PolicyFactory
                                                            ) -> None:
    policy = make_policy(make_settings(chat_space_allowlist=SPACE))
    decisions = await policy.authorize_recipients(ctx(), [chat(SPACE)])
    assert allowed(decisions) == set()


@pytest.mark.parametrize(
    "members",
    [
        frozenset({ORGANIZER, EXTERNAL}),
        frozenset({ORGANIZER, OTHER_EMPLOYEE}),  # non-participant member
        frozenset({ORGANIZER, ATTENDEE}),  # attendee member under ORGANIZER_ONLY
        frozenset(),
    ],
)
async def test_chat_space_every_member_must_be_authorized(
    make_policy: PolicyFactory, members: frozenset[str]
) -> None:
    async def resolver(_: str) -> frozenset[str]:
        return members

    policy = make_policy(make_settings(chat_space_allowlist=SPACE),
                         space_member_resolver=resolver)
    decisions = await policy.authorize_recipients(ctx(), [chat(SPACE)])
    assert allowed(decisions) == set()


async def test_chat_space_members_all_authorized(make_policy: PolicyFactory) -> None:
    async def resolver(_: str) -> frozenset[str]:
        return frozenset({ORGANIZER, ATTENDEE})

    policy = make_policy(make_settings(chat_space_allowlist=SPACE,
                                       recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES"),
                         space_member_resolver=resolver)
    decisions = await policy.authorize_recipients(ctx(), [chat(SPACE)])
    assert allowed(decisions) == {SPACE}


async def test_resolver_failure_fails_closed(make_policy: PolicyFactory) -> None:
    async def resolver(_: str) -> frozenset[str]:
        raise RuntimeError("chat api down")

    policy = make_policy(make_settings(chat_space_allowlist=SPACE),
                         space_member_resolver=resolver)
    decisions = await policy.authorize_recipients(ctx(), [chat(SPACE)])
    assert allowed(decisions) == set()
    assert decisions[0].reason == "Authorization check failed"


async def test_external_organizer_context_denies_all(make_policy: PolicyFactory) -> None:
    context = ctx().model_copy(update={"organizer_email": EXTERNAL})
    decisions = await make_policy().authorize_recipients(context, [email(ORGANIZER)])
    assert allowed(decisions) == set()
