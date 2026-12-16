"""Invitation policy, internal-domain matching and sensitivity classification."""

from __future__ import annotations

import pytest
from sec_helpers import (
    ATTENDEE,
    BOT,
    EXTERNAL,
    INACTIVE_USER,
    ORGANIZER,
    PolicyFactory,
    attendee,
    make_event,
    make_settings,
)

from app.domain.enums import Environment, OperatingMode, Sensitivity, SkipReason


@pytest.mark.parametrize(
    ("email", "internal"),
    [
        ("alex.rivera@orcarehab.com", True),
        ("ALEX.RIVERA@ORCAREHAB.COM", True),
        ("  alex.rivera@orcarehab.com ", True),
        ("alex.rivera@orcarehab.com.", True),
        ("alex@orcarehab.com.evil.com", False),
        ("alex@evil-orcarehab.com", False),
        ("alex@orcarehab.co", False),
        ("alex@sub.orcarehab.com", False),
        ("alex@orcarehаb.com", False),  # Cyrillic 'а' lookalike
        ("alex@example.com", False),
        ("alex", False),
        ("", False),
        ("@orcarehab.com", False),
        ("a@b@orcarehab.com", False),
        ("Alex <alex@orcarehab.com>", False),
    ],
)
def test_is_internal_exact_domain(make_policy: PolicyFactory, email: str, internal: bool
                                  ) -> None:
    assert make_policy().is_internal(email) is internal


def test_listed_subdomain_alias_is_internal(make_policy: PolicyFactory) -> None:
    policy = make_policy(make_settings(internal_domains="clinic.orcarehab.com,ORCA-alias.org"))
    assert policy.is_internal("x@clinic.orcarehab.com")
    assert policy.is_internal("x@orca-alias.org")
    assert not policy.is_internal("x@other.orcarehab.com")


@pytest.mark.parametrize(
    ("title", "level"),
    [
        ("Weekly operations sync", Sensitivity.STANDARD),
        ("HR sync with manager", Sensitivity.HR),
        ("Performance Review - Q4", Sensitivity.HR),
        ("performance-review follow-up", Sensitivity.HR),
        ("Patient case review", Sensitivity.CLINICAL),
        ("Clinical huddle", Sensitivity.CLINICAL),
        ("Legal: vendor contract", Sensitivity.CONFIDENTIAL),
        ("Board prep", Sensitivity.CONFIDENTIAL),
        ("HR + patient escalation", Sensitivity.CLINICAL),  # most restrictive wins
        ("Chrome rollout", Sensitivity.STANDARD),  # 'hr' inside a word is not a match
        ("Three-way thread", Sensitivity.STANDARD),
        ("", Sensitivity.STANDARD),
    ],
)
def test_classify_sensitivity(make_policy: PolicyFactory, title: str, level: Sensitivity
                              ) -> None:
    assert make_policy().classify_sensitivity(make_event(summary=title)) == level


def test_custom_keyword_defaults_to_confidential(make_policy: PolicyFactory) -> None:
    policy = make_policy(make_settings(sensitive_title_keywords="project falcon"))
    assert policy.classify_sensitivity(make_event(summary="Project Falcon kickoff")) == (
        Sensitivity.CONFIDENTIAL
    )


async def test_valid_synthetic_invitation_allowed(make_policy: PolicyFactory) -> None:
    d = await make_policy().evaluate_invitation(make_event())
    assert d.allowed, d.reason


async def test_bot_must_be_attendee(make_policy: PolicyFactory) -> None:
    event = make_event(attendees=(attendee(ORGANIZER, organizer=True), attendee(ATTENDEE)))
    d = await make_policy().evaluate_invitation(event)
    assert not d.allowed
    assert d.code == SkipReason.POLICY_DENIED


@pytest.mark.parametrize("organizer", [EXTERNAL, None, "alex@orcarehab.com.evil.com"])
async def test_external_organizer_rejected(make_policy: PolicyFactory, organizer: str | None
                                           ) -> None:
    d = await make_policy().evaluate_invitation(make_event(organizer_email=organizer))
    assert not d.allowed
    assert d.code == SkipReason.EXTERNAL_ORGANIZER


async def test_bot_organized_event_rejected(make_policy: PolicyFactory) -> None:
    d = await make_policy().evaluate_invitation(make_event(organizer_email=BOT))
    assert not d.allowed


async def test_inactive_organizer_rejected(make_policy: PolicyFactory) -> None:
    d = await make_policy().evaluate_invitation(make_event(organizer_email=INACTIVE_USER))
    assert not d.allowed
    assert d.code == SkipReason.POLICY_DENIED


async def test_no_meet_link(make_policy: PolicyFactory) -> None:
    d = await make_policy().evaluate_invitation(
        make_event(meeting_code=None, meet_uri=None, meet_space_name=None))
    assert not d.allowed
    assert d.code == SkipReason.NO_CONFERENCE
    d = await make_policy().evaluate_invitation(
        make_event(meeting_code=None, meet_uri="https://zoom.example.com/j/1"))
    assert not d.allowed
    assert d.code == SkipReason.NO_CONFERENCE


@pytest.mark.parametrize("mode", [OperatingMode.MOCK, OperatingMode.READ_ONLY,
                                  OperatingMode.PREVIEW])
async def test_real_data_blocked_outside_production(make_policy: PolicyFactory,
                                                    mode: OperatingMode) -> None:
    extra = {"ai_provider_allowlist": "mock"}
    settings = make_settings(mode=mode, allow_real_meeting_data=True, **extra)
    d = await make_policy(settings).evaluate_invitation(make_event(is_synthetic=False))
    assert not d.allowed
    assert d.code == SkipReason.REAL_DATA_BLOCKED


async def test_real_data_pilot_requires_flag(make_policy: PolicyFactory) -> None:
    base = {"mode": OperatingMode.PILOT, "pilot_organizer_allowlist": ORGANIZER}
    d = await make_policy(make_settings(**base)).evaluate_invitation(
        make_event(is_synthetic=False))
    assert d.code == SkipReason.REAL_DATA_BLOCKED
    d = await make_policy(make_settings(**base, allow_real_meeting_data=True)
                          ).evaluate_invitation(make_event(is_synthetic=False))
    assert d.allowed, d.reason


async def test_pilot_allowlist(make_policy: PolicyFactory) -> None:
    settings = make_settings(mode=OperatingMode.PILOT, pilot_organizer_allowlist=ATTENDEE)
    d = await make_policy(settings).evaluate_invitation(make_event())
    assert not d.allowed
    assert d.code == SkipReason.NOT_IN_PILOT_ALLOWLIST
    settings = make_settings(mode=OperatingMode.PILOT,
                             pilot_organizer_allowlist=ORGANIZER.upper())
    assert (await make_policy(settings).evaluate_invitation(make_event())).allowed


async def test_production_accepts_real_meeting(make_policy: PolicyFactory) -> None:
    settings = make_settings(
        environment=Environment.PRODUCTION, mode=OperatingMode.PRODUCTION,
        production_enabled=True,
    )
    d = await make_policy(settings).evaluate_invitation(make_event(is_synthetic=False))
    assert d.allowed, d.reason
