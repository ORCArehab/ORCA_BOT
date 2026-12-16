"""Test doubles injected through ``build_container(..., **overrides)``.

Only used where the scenario is NOT about the replaced concern (e.g. the permissive request
verifier is used in workflow scenarios; auth scenarios use the real verifier)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .people import ADMIN, HR_ORGANIZER, INTERNAL_PEOPLE

SIM_REFRESH_TOKEN = "1//sim-refresh-token-initial"
SIM_CLIENT_SECRET = "sim-oauth-client-secret-DO-NOT-LOG"
CHANNEL_TOKEN = "sim-channel-token-0b9f4c"
SIM_OIDC = "Bearer sim-oidc-token"


def oauth_secret_json(refresh_token: str = SIM_REFRESH_TOKEN) -> str:
    return json.dumps({
        "type": "authorized_user",
        "client_id": "sim-oauth-client-id.test.invalid",
        "client_secret": SIM_CLIENT_SECRET,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
    })


class SimSecretProvider:
    """In-memory SecretProvider keyed by Secret Manager resource name."""

    def __init__(self, settings: Any) -> None:
        self.values: dict[str, str] = {
            settings.google_oauth_secret_name: oauth_secret_json(),
            settings.calendar_channel_token_secret_name: CHANNEL_TOKEN,
        }
        self.reads: list[str] = []
        self.writes: list[str] = []

    async def get_secret(self, name: str) -> str:
        self.reads.append(name)
        if name in self.values:
            return self.values[name]
        low = name.lower()
        if "oauth" in low:
            return self.values[next(k for k in self.values if "oauth" in k.lower())]
        if "channel" in low:
            return CHANNEL_TOKEN
        if any(p in low for p in ("openai", "anthropic", "gemini", "key")):
            return "sk-sim-unused"
        from app.core.exceptions import NotFoundError

        raise NotFoundError(f"secret {name} not found")

    async def set_secret(self, name: str, value: str) -> None:
        self.writes.append(name)
        self.values[name] = value


class PermissiveVerifier:
    """RequestVerifier double: requires the headers to be PRESENT (and the channel token to
    match) but does not check JWT signatures."""

    def __init__(self, channel_token: str = CHANNEL_TOKEN) -> None:
        self.channel_token = channel_token
        self.oidc_calls: list[tuple[str | None, tuple[str, ...]]] = []

    async def verify_google_oidc(self, authorization_header: str | None, *,
                                 allowed_service_accounts: Sequence[str]) -> str:
        from app.core.exceptions import WebhookVerificationError

        self.oidc_calls.append((authorization_header, tuple(allowed_service_accounts)))
        if not authorization_header or not authorization_header.startswith("Bearer "):
            raise WebhookVerificationError("missing bearer token")
        return (list(allowed_service_accounts) or
                ["sim-caller@orca-ai-test.iam.gserviceaccount.com"])[0]

    async def verify_calendar_channel_token(self, token: str | None) -> None:
        from app.core.exceptions import WebhookVerificationError

        if token != self.channel_token:
            raise WebhookVerificationError("bad channel token")

    async def verify_chat_request(self, authorization_header: str | None) -> None:
        from app.core.exceptions import WebhookVerificationError

        if not authorization_header or not authorization_header.startswith("Bearer "):
            raise WebhookVerificationError("missing bearer token")


class SimDirectory:
    """Directory port double (synthetic org chart). ``deactivate`` emulates offboarding."""

    def __init__(self) -> None:
        from app.domain.enums import Role
        from app.domain.models import DirectoryUser

        self._DirectoryUser = DirectoryUser
        self.users: dict[str, Any] = {}
        for e in INTERNAL_PEOPLE:
            roles = frozenset({Role.EMPLOYEE})
            dept = None
            if e == HR_ORGANIZER:
                roles = frozenset({Role.EMPLOYEE, Role.HR})
                dept = "Human Resources"
            if e == ADMIN:
                roles = frozenset({Role.EMPLOYEE, Role.ADMIN})
                dept = "IT"
            self.users[e] = DirectoryUser(email=e, display_name=e.split("@")[0], active=True,
                                          roles=roles, department=dept)
        self.lookups: list[str] = []

    async def get_user(self, email: str) -> Any:
        self.lookups.append(email)
        return self.users.get(email.lower())

    def deactivate(self, email: str) -> None:
        u = self.users[email]
        self.users[email] = u.model_copy(update={"active": False})

    def remove(self, email: str) -> None:
        self.users.pop(email, None)
