"""Startup security guard.

``validate_runtime_security(settings)`` returns a list of human-readable findings (no secret
values). Agent 1 calls :func:`enforce_runtime_security` at startup:

* ``environment in {staging, production}`` → any finding is **fatal** (ConfigurationError).
* ``environment in {local, test}`` → findings are logged as warnings only.

Findings that depend on the deployment environment (e.g. empty OIDC allowlists) are only
reported for staging/production; mode/delivery/provider invariants are reported everywhere.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Final

from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.domain.enums import AIProviderName, Environment, OperatingMode, TranscriptPersistence
from app.permissions.policy import VALID_RECIPIENT_POLICIES
from app.security.auth import debug_auth_allowed
from app.security.secrets import LOCAL_SECRET_ENV_PREFIX
from app.security.verification import (
    CHAT_AUTH_MODES,
    CHAT_MODE_ADDON,
    CHAT_MODE_PROJECT_NUMBER,
    chat_auth_mode,
)

logger = logging.getLogger(__name__)

DEPLOYED_ENVIRONMENTS: Final = frozenset({Environment.STAGING, Environment.PRODUCTION})
PUBLIC_EMAIL_DOMAINS: Final = frozenset(
    {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com",
     "aol.com", "proton.me", "protonmail.com", "live.com", "msn.com", "example.com"}
)


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower() if "@" in email else ""


def validate_runtime_security(
    settings: Settings, *, environ: Mapping[str, str] | None = None
) -> list[str]:
    env = os.environ if environ is None else environ
    errors: list[str] = []
    deployed = settings.environment in DEPLOYED_ENVIRONMENTS
    internal = settings.all_internal_domains

    # --- universal invariants -----------------------------------------------------------------
    if settings.delivery_enabled and settings.mode not in (
        OperatingMode.PILOT, OperatingMode.PRODUCTION
    ):
        errors.append(f"ORCA_DELIVERY_ENABLED=true is not allowed in mode {settings.mode}")
    if settings.ai_provider != AIProviderName.MOCK and (
        settings.ai_provider not in settings.ai_provider_allowlist
    ):
        errors.append(f"AI provider {settings.ai_provider} is not allowlisted")
    if settings.ai_fallback_provider is not None and (
        settings.ai_fallback_provider not in settings.ai_provider_allowlist
    ):
        errors.append("AI fallback provider is not allowlisted")
    if settings.mode == OperatingMode.MOCK and settings.ai_provider != AIProviderName.MOCK:
        errors.append("MOCK mode must use the mock AI provider")
    if settings.mode == OperatingMode.READ_ONLY and settings.ai_provider != AIProviderName.MOCK:
        errors.append("READ_ONLY mode must not configure a real AI provider")
    if settings.allow_real_meeting_data and settings.mode != OperatingMode.PILOT:
        errors.append("ORCA_ALLOW_REAL_MEETING_DATA is only meaningful (and allowed) in PILOT")
    if settings.recipient_policy.strip().upper() not in VALID_RECIPIENT_POLICIES:
        errors.append(f"Unknown ORCA_RECIPIENT_POLICY {settings.recipient_policy!r}")
    if settings.mode in (OperatingMode.PREVIEW, OperatingMode.PILOT) and (
        not settings.require_manual_approval
    ):
        errors.append("PREVIEW/PILOT require manual approval")
    if settings.mode == OperatingMode.PRODUCTION and (
        not settings.production_enabled or settings.environment != Environment.PRODUCTION
    ):
        errors.append("PRODUCTION mode requires ORCA_PRODUCTION_ENABLED and environment=production")
    if settings.mode == OperatingMode.MOCK and settings.environment == Environment.PRODUCTION:
        errors.append("MOCK mode is not allowed in the production environment")
    if settings.mode == OperatingMode.PRODUCTION and settings.ai_provider == AIProviderName.MOCK:
        errors.append("PRODUCTION mode must not use the mock AI provider")
    if _domain(settings.bot_email) not in internal:
        errors.append("ORCA_BOT_EMAIL must be in an internal domain")
    for d in internal:
        if d in PUBLIC_EMAIL_DOMAINS or "." not in d:
            errors.append(f"Internal domain {d!r} is a public/invalid domain")
    for e in settings.pilot_organizer_allowlist:
        if _domain(e) not in internal:
            errors.append("Pilot organizer allowlist contains an external address")
            break
    for e in settings.pilot_recipient_allowlist:
        if _domain(e) not in internal:
            errors.append("Pilot recipient allowlist contains an external address")
            break
    for space in settings.chat_space_allowlist:
        if not space.startswith("spaces/"):
            errors.append("Chat space allowlist entries must be 'spaces/{id}' resource names")
            break
    if settings.transcript_persistence == TranscriptPersistence.PERSISTENT and not getattr(
        settings, "transcript_persistence_approved", False
    ):
        errors.append(
            "TRANSCRIPT_PERSISTENCE=PERSISTENT requires an explicit, documented approval flag"
        )

    chat_mode = chat_auth_mode(settings)
    if chat_mode not in CHAT_AUTH_MODES:
        errors.append(f"Unknown ORCA_CHAT_APP_AUTH_MODE {settings.chat_app_auth_mode!r}")

    # --- deployed environments only -------------------------------------------------------------
    if deployed:
        if chat_mode == CHAT_MODE_PROJECT_NUMBER and not (
            settings.chat_app_project_number.strip().isdigit()
        ):
            errors.append("chat_app_auth_mode=project_number requires a numeric "
                          "ORCA_CHAT_APP_PROJECT_NUMBER")
        if chat_mode == CHAT_MODE_ADDON:
            sa = settings.chat_addon_service_account.strip()
            if not sa or "@" not in sa:
                errors.append("chat_app_auth_mode=addon requires ORCA_CHAT_ADDON_SERVICE_ACCOUNT")
            if not settings.chat_app_audience.strip().startswith("https://"):
                errors.append("chat_app_auth_mode=addon requires an https ORCA_CHAT_APP_AUDIENCE")
        if chat_mode in CHAT_AUTH_MODES and chat_mode != CHAT_MODE_PROJECT_NUMBER and (
            settings.chat_app_audience.strip()
            and not settings.chat_app_audience.strip().startswith("https://")
        ):
            errors.append("ORCA_CHAT_APP_AUDIENCE must be an https URL")
        if debug_auth_allowed(settings):  # pragma: no cover - structural invariant
            errors.append("Debug header authentication would be accepted")
        if settings.mode == OperatingMode.MOCK:
            errors.append(f"MOCK mode is not allowed in {settings.environment}")
        if not settings.pubsub_push_service_account.strip():
            errors.append("ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT (OIDC allowlist) is empty")
        if not settings.tasks_invoker_service_account.strip():
            errors.append("ORCA_TASKS_INVOKER_SERVICE_ACCOUNT (OIDC allowlist) is empty")
        if not settings.scheduler_service_account.strip():
            errors.append("ORCA_SCHEDULER_SERVICE_ACCOUNT (OIDC allowlist) is empty")
        aud = settings.push_auth_audience.strip()
        if not aud.startswith("https://") or "localhost" in aud or "127.0.0.1" in aud:
            errors.append("ORCA_PUSH_AUTH_AUDIENCE must be the https service URL")
        if not settings.public_base_url.startswith("https://"):
            errors.append("ORCA_PUBLIC_BASE_URL must use https")
        if any(k.startswith(LOCAL_SECRET_ENV_PREFIX) for k in env):
            errors.append(
                f"{LOCAL_SECRET_ENV_PREFIX}* variables present: LocalSecretProvider is "
                "forbidden outside local/test"
            )
        if settings.transcript_persistence == TranscriptPersistence.TEMPORARY and (
            settings.transcript_retention_days > 30
        ):
            errors.append("TEMPORARY transcript retention must not exceed 30 days")
        if settings.log_level.upper() == "DEBUG" and settings.environment == Environment.PRODUCTION:
            errors.append("DEBUG logging is not allowed in production")
        if "PROJECT" in settings.calendar_channel_token_secret_name.split("/"):
            errors.append("Calendar channel token secret name still uses the PROJECT placeholder")
        if "PROJECT" in settings.google_oauth_secret_name.split("/"):
            errors.append("Bot OAuth secret name still uses the PROJECT placeholder")
    return errors


def enforce_runtime_security(settings: Settings, *,
                             environ: Mapping[str, str] | None = None) -> list[str]:
    """Raise ConfigurationError in staging/production if any finding exists; otherwise log
    findings as warnings and return them."""
    findings = validate_runtime_security(settings, environ=environ)
    if findings and settings.environment in DEPLOYED_ENVIRONMENTS:
        for f in findings:
            logger.error("security configuration violation", extra={"finding": f})
        raise ConfigurationError(
            f"{len(findings)} security configuration violation(s): " + "; ".join(findings)
        )
    for f in findings:
        logger.warning("security configuration finding", extra={"finding": f})
    return findings
