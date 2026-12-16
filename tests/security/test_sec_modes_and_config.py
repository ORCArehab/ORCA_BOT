"""Regression: operating-mode capability matrix, Settings invariants, runtime config guard,
security factory selection."""

from __future__ import annotations

import dataclasses
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sec_helpers import NOW, make_settings

from app.core.clock import FrozenClock
from app.core.exceptions import ConfigurationError
from app.domain.enums import (
    AIProviderName,
    Environment,
    OperatingMode,
    TranscriptPersistence,
)
from app.domain.modes import Capabilities, capabilities_for
from app.security.config_guard import enforce_runtime_security, validate_runtime_security
from app.security.factory import LOCAL_CALENDAR_CHANNEL_TOKEN, build_security
from app.security.secrets import LocalSecretProvider, SecretManagerProvider
from app.security.verification import GoogleRequestVerifier, StaticTestVerifier

M = OperatingMode

# Exact expected table. Any loosening must be reviewed by security and updated here.
EXPECTED: dict[OperatingMode, dict[str, bool]] = {
    M.MOCK: dict(use_real_google=False, modify_calendar=True, create_subscriptions=True,
                 retrieve_transcripts=True, run_ai=True, use_real_ai=False,
                 external_delivery=False, require_approval=False,
                 restrict_to_pilot_allowlist=False, join_by_phone=True),
    M.READ_ONLY: dict(use_real_google=True, modify_calendar=False, create_subscriptions=True,
                      retrieve_transcripts=True, run_ai=False, use_real_ai=False,
                      external_delivery=False, require_approval=True,
                      restrict_to_pilot_allowlist=False, join_by_phone=False),
    M.PREVIEW: dict(use_real_google=True, modify_calendar=False, create_subscriptions=True,
                    retrieve_transcripts=True, run_ai=True, use_real_ai=True,
                    external_delivery=False, require_approval=True,
                    restrict_to_pilot_allowlist=False, join_by_phone=True),
    M.PILOT: dict(use_real_google=True, modify_calendar=True, create_subscriptions=True,
                  retrieve_transcripts=True, run_ai=True, use_real_ai=True,
                  external_delivery=True, require_approval=True,
                  restrict_to_pilot_allowlist=True, join_by_phone=True),
    M.PRODUCTION: dict(use_real_google=True, modify_calendar=True, create_subscriptions=True,
                       retrieve_transcripts=True, run_ai=True, use_real_ai=True,
                       external_delivery=True, require_approval=False,
                       restrict_to_pilot_allowlist=False, join_by_phone=True),
}


@pytest.mark.parametrize("mode", list(OperatingMode))
def test_capability_matrix_exact(mode: OperatingMode) -> None:
    assert dataclasses.asdict(capabilities_for(mode)) == EXPECTED[mode]


def test_capability_fields_unchanged() -> None:
    assert {f.name for f in dataclasses.fields(Capabilities)} == set(EXPECTED[M.MOCK])


def test_mode_safety_properties() -> None:
    mock = capabilities_for(M.MOCK)
    assert not (mock.use_real_google)
    assert not (mock.use_real_ai)
    assert not (mock.external_delivery)
    ro = capabilities_for(M.READ_ONLY)
    assert not (ro.run_ai)
    assert not (ro.use_real_ai)
    assert not (ro.external_delivery)
    assert not (ro.modify_calendar)
    assert not capabilities_for(M.PREVIEW).external_delivery
    assert capabilities_for(M.PREVIEW).require_approval
    assert capabilities_for(M.PILOT).require_approval
    assert capabilities_for(M.PILOT).restrict_to_pilot_allowlist
    for mode in OperatingMode:
        caps = capabilities_for(mode)
        assert caps.run_ai or not caps.use_real_ai  # real AI implies AI enabled
    assert dataclasses.is_dataclass(mock)
    with pytest.raises(dataclasses.FrozenInstanceError):
        mock.external_delivery = True  # type: ignore[misc]


# ---------------------------------------------------------------------------------------------
# Settings invariants
# ---------------------------------------------------------------------------------------------


def test_settings_defaults_are_safe() -> None:
    s = make_settings(environment=Environment.LOCAL)
    assert s.mode == M.MOCK
    assert s.delivery_enabled is False
    assert s.ai_provider == AIProviderName.MOCK
    assert s.transcript_persistence == TranscriptPersistence.REFERENCE_ONLY
    assert s.recipient_policy == "ORGANIZER_ONLY"
    assert s.allow_real_meeting_data is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": M.PRODUCTION, "environment": Environment.PRODUCTION},  # flag missing
        {"mode": M.PRODUCTION, "production_enabled": True, "environment": Environment.STAGING},
        {"mode": M.MOCK, "environment": Environment.PRODUCTION},
        {"ai_provider": "openai"},  # not allowlisted
        {"ai_fallback_provider": "anthropic"},  # fallback not allowlisted
        {"mode": M.PILOT},  # PILOT without organizer allowlist
    ],
)
def test_settings_invariants_reject(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**kwargs)


@pytest.mark.parametrize("mode", [M.PREVIEW, M.PILOT])
def test_preview_pilot_force_manual_approval(mode: OperatingMode) -> None:
    s = make_settings(mode=mode, require_manual_approval=False,
                      pilot_organizer_allowlist="alex.rivera@orcarehab.com")
    assert s.require_manual_approval is True


def test_fallback_provider_allowlisted_ok() -> None:
    s = make_settings(ai_provider="openai", ai_fallback_provider="anthropic",
                      ai_provider_allowlist="openai,anthropic")
    assert s.ai_fallback_provider == AIProviderName.ANTHROPIC


# ---------------------------------------------------------------------------------------------
# Runtime config guard
# ---------------------------------------------------------------------------------------------

GOOD_PROD: dict[str, Any] = {
    "environment": Environment.PRODUCTION, "mode": M.PRODUCTION, "production_enabled": True,
    "ai_provider": "openai", "ai_provider_allowlist": "openai",
    "public_base_url": "https://orca-ai-xyz.a.run.app",
    "push_auth_audience": "https://orca-ai-xyz.a.run.app",
    "pubsub_push_service_account": "push@orca-prod.iam.gserviceaccount.com",
    "tasks_invoker_service_account": "tasks@orca-prod.iam.gserviceaccount.com",
    "scheduler_service_account": "sched@orca-prod.iam.gserviceaccount.com",
    "calendar_channel_token_secret_name":
        "projects/orca-prod/secrets/orca-ai-calendar-channel-token/versions/latest",
    "google_oauth_secret_name": "projects/orca-prod/secrets/orca-ai-bot-oauth/versions/latest",
    "delivery_enabled": True,
    "chat_app_project_number": "123456789012",
}


def test_guard_clean_production_config() -> None:
    assert validate_runtime_security(make_settings(**GOOD_PROD), environ={}) == []


def test_guard_clean_local_defaults() -> None:
    assert validate_runtime_security(make_settings(), environ={}) == []


@pytest.mark.parametrize(
    ("override", "needle"),
    [
        ({"pubsub_push_service_account": ""}, "PUBSUB_PUSH"),
        ({"tasks_invoker_service_account": ""}, "TASKS_INVOKER"),
        ({"scheduler_service_account": ""}, "SCHEDULER"),
        ({"push_auth_audience": "http://localhost:8080"}, "PUSH_AUTH_AUDIENCE"),
        ({"public_base_url": "http://orca"}, "PUBLIC_BASE_URL"),
        ({"ai_provider": "mock", "ai_provider_allowlist": "mock"}, "mock AI"),
        ({"transcript_persistence": "PERSISTENT"}, "PERSISTENT"),
        ({"log_level": "DEBUG"}, "DEBUG"),
        ({"pilot_recipient_allowlist": "x@example.com"}, "external"),
        ({"internal_domains": "gmail.com"}, "public"),
        ({"chat_space_allowlist": "general"}, "spaces/"),
        ({"recipient_policy": "EVERYONE"}, "RECIPIENT_POLICY"),
        ({"calendar_channel_token_secret_name":
          "projects/PROJECT/secrets/x/versions/latest"}, "placeholder"),
    ],
)
def test_guard_production_findings(override: dict[str, Any], needle: str) -> None:
    findings = validate_runtime_security(make_settings(**{**GOOD_PROD, **override}), environ={})
    assert any(needle in f for f in findings), findings


@pytest.mark.parametrize(
    ("override", "needle"),
    [
        ({"chat_app_auth_mode": "bogus"}, "CHAT_APP_AUTH_MODE"),
        ({"chat_app_project_number": ""}, "PROJECT_NUMBER"),
        ({"chat_app_auth_mode": "addon"}, "CHAT_ADDON_SERVICE_ACCOUNT"),
        ({"chat_app_auth_mode": "addon",
          "chat_addon_service_account": "service-1@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"},
         "CHAT_APP_AUDIENCE"),
        ({"chat_app_auth_mode": "endpoint_url", "chat_app_audience": "http://x/chat/events"},
         "https"),
    ],
)
def test_guard_chat_auth_mode(override: dict[str, Any], needle: str) -> None:
    findings = validate_runtime_security(make_settings(**{**GOOD_PROD, **override}), environ={})
    assert any(needle in f for f in findings), findings


def test_guard_chat_addon_complete_is_clean() -> None:
    s = make_settings(**{**GOOD_PROD, "chat_app_auth_mode": "addon",
                         "chat_addon_service_account":
                             "service-1@gcp-sa-gsuiteaddons.iam.gserviceaccount.com",
                         "chat_app_audience": "https://orca-ai-xyz.a.run.app/chat/events"})
    assert validate_runtime_security(s, environ={}) == []


def test_guard_local_secret_env_in_production() -> None:
    findings = validate_runtime_security(
        make_settings(**GOOD_PROD), environ={"ORCA_LOCAL_SECRET__ORCA_AI_BOT_OAUTH": "x"})
    assert any("LocalSecretProvider" in f for f in findings)


def test_guard_delivery_outside_pilot_production() -> None:
    for mode in (M.MOCK, M.READ_ONLY, M.PREVIEW):
        findings = validate_runtime_security(make_settings(mode=mode, delivery_enabled=True),
                                             environ={})
        assert any("DELIVERY_ENABLED" in f for f in findings), mode


def test_guard_mock_in_staging_and_real_data_flag() -> None:
    findings = validate_runtime_security(
        make_settings(environment=Environment.STAGING, mode=M.MOCK), environ={})
    assert any("MOCK mode is not allowed" in f for f in findings)
    findings = validate_runtime_security(
        make_settings(mode=M.PREVIEW, allow_real_meeting_data=True), environ={})
    assert any("ALLOW_REAL_MEETING_DATA" in f for f in findings)


def test_enforce_fatal_in_deployed_warn_locally() -> None:
    with pytest.raises(ConfigurationError):
        enforce_runtime_security(
            make_settings(**{**GOOD_PROD, "pubsub_push_service_account": ""}), environ={})
    findings = enforce_runtime_security(make_settings(delivery_enabled=True), environ={})
    assert findings  # returned, not raised, in local/test


# ---------------------------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------------------------


async def test_factory_local_selects_local_impls() -> None:
    async with httpx.AsyncClient() as http:
        bundle = build_security(make_settings(), uow_factory=None, clock=FrozenClock(NOW),
                                http=http)
    assert isinstance(bundle.secrets, LocalSecretProvider)
    assert isinstance(bundle.request_verifier, StaticTestVerifier)
    await bundle.request_verifier.verify_calendar_channel_token(LOCAL_CALENDAR_CHANNEL_TOKEN)
    assert await bundle.directory.get_user("morgan.diaz@orcarehab.com") is not None
    assert {f.name for f in dataclasses.fields(bundle)} == {
        "secrets", "directory", "policy", "audit", "redactor", "request_verifier"}


async def test_factory_production_selects_google_impls() -> None:
    async with httpx.AsyncClient() as http:
        bundle = build_security(make_settings(**GOOD_PROD), uow_factory=None,
                                clock=FrozenClock(NOW), http=http)
    assert isinstance(bundle.secrets, SecretManagerProvider)
    assert isinstance(bundle.request_verifier, GoogleRequestVerifier)
    # synthetic directory users (incl. synthetic ADMIN) are NOT loaded in deployed envs
    assert await bundle.directory.get_user("morgan.diaz@orcarehab.com") is None


@pytest.mark.parametrize("env", [Environment.STAGING, Environment.PRODUCTION])
def test_local_secret_provider_refused_outside_local(env: Environment) -> None:
    kwargs: dict[str, Any] = GOOD_PROD if env == Environment.PRODUCTION else {
        "environment": env, "mode": M.PREVIEW}
    with pytest.raises(ConfigurationError):
        LocalSecretProvider(make_settings(**kwargs))
