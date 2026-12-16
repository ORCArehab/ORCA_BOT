"""DI factory for the security area (called by ``app.container.build_container``).

Selection rules:

* ``environment in {local, test}`` → :class:`LocalSecretProvider` (seeded with a fixed,
  non-secret local calendar channel token unless ``ORCA_LOCAL_SECRET__...`` overrides it)
  and :class:`StaticTestVerifier`.
* ``environment in {staging, production}`` → :class:`SecretManagerProvider` (ADC) and
  :class:`GoogleRequestVerifier`. The local implementations refuse to construct there.
* Directory: :class:`MockDirectory` for now (the Employee Portal adapter will replace it;
  see ``app/permissions/directory.py``). Synthetic users are loaded only in local/test; in
  staging/production the directory is EMPTY, so every verified org user is EMPLOYEE and no
  ADMIN/IT role exists until a real Directory adapter is wired (documented limitation).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.audit.service import AuditService
from app.core.config import Settings
from app.domain.ports import (
    AuditLogger,
    Clock,
    Directory,
    MeetingPolicy,
    Redactor,
    RequestVerifier,
    SecretProvider,
    UnitOfWorkFactory,
)
from app.permissions.directory import MockDirectory
from app.permissions.policy import DefaultMeetingPolicy
from app.security.redaction import Redactor as DefaultRedactor
from app.security.secrets import (
    LOCAL_ENVIRONMENTS,
    LocalSecretProvider,
    SecretManagerProvider,
    local_env_var_for,
)
from app.security.verification import GoogleRequestVerifier, StaticTestVerifier

# Fixed, publicly known value used only by LocalSecretProvider in local/test.
LOCAL_CALENDAR_CHANNEL_TOKEN = "local-test-channel-token"  # noqa: S105


@dataclass(frozen=True)
class SecurityBundle:
    secrets: SecretProvider
    directory: Directory
    policy: MeetingPolicy
    audit: AuditLogger
    redactor: Redactor
    request_verifier: RequestVerifier


def build_security(
    settings: Settings,
    *,
    uow_factory: UnitOfWorkFactory | None,
    clock: Clock,
    http: httpx.AsyncClient,
    directory: Directory | None = None,
) -> SecurityBundle:
    """``directory`` (optional) overrides the default directory for BOTH the policy and the
    returned bundle (which the container exposes to ``get_principal``), so a container-level
    directory override reaches every authorization decision consistently."""
    secrets: SecretProvider
    verifier: RequestVerifier
    if settings.environment in LOCAL_ENVIRONMENTS:
        import os

        seed: dict[str, str] = {}
        if local_env_var_for(settings.calendar_channel_token_secret_name) not in os.environ:
            seed[settings.calendar_channel_token_secret_name] = LOCAL_CALENDAR_CHANNEL_TOKEN
        secrets = LocalSecretProvider(settings, initial=seed)
        verifier = StaticTestVerifier(settings, secrets=secrets)
    else:
        secrets = SecretManagerProvider(settings)
        verifier = GoogleRequestVerifier(settings, secrets=secrets, clock=clock, http=http)

    # Synthetic users (incl. synthetic ADMIN/IT) exist ONLY in local/test: in deployed
    # environments a real address colliding with a synthetic one must not gain roles.
    if directory is None:
        directory = MockDirectory() if settings.environment in LOCAL_ENVIRONMENTS else (
            MockDirectory(users=())
        )
    policy = DefaultMeetingPolicy(settings, directory, uow_factory=uow_factory)
    audit = AuditService(uow_factory, clock)
    return SecurityBundle(
        secrets=secrets,
        directory=directory,
        policy=policy,
        audit=audit,
        redactor=DefaultRedactor(),
        request_verifier=verifier,
    )
