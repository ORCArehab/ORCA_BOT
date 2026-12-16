"""Google Chat adapter — posts as the **Chat app** (app authentication, scope ``chat.bot``).

Verified against developers.google.com (Dec 2026):

* ``POST https://chat.googleapis.com/v1/{parent=spaces/*}/messages`` with query ``requestId``
  (idempotent: repeating a requestId returns the already-created message, unchanged; must be
  the same credentials) and ``messageReplyOption``. The ``threadKey`` *query* parameter is
  deprecated — the thread key goes in the body as ``thread.threadKey``. App-authenticated
  messages may contain ``text`` and ``cardsV2``. Max message size 32,000 bytes.
* ``GET https://chat.googleapis.com/v1/{parent=spaces/*}/members`` — ``pageSize`` ≤ 1000,
  ``pageToken``, ``filter`` (e.g. ``member.type = "HUMAN"``), ``showGroups``. With app auth the
  list excludes Chat-app memberships and ``showInvited`` is unavailable (user auth only), so
  pending invitations may not be visible at all: allowlisted spaces must be restricted spaces
  managed by an admin (see docs/_sections/chat_gmail_setup.md). Any INVITED membership that
  *is* returned is checked like a JOINED one.
  The ``User`` object has ``name`` = ``users/{id}`` (same id as the Admin SDK Directory /
  People API id), ``displayName``, ``type`` and an ``email`` field which Google documents as
  populated for **user**-authenticated calls; for app auth the docs do not promise it. This
  adapter therefore uses ``member.email`` when present and otherwise resolves ``users/{id}``
  through a :class:`MemberEmailResolver`; if any member cannot be resolved the whole space is
  reported as unverifiable (fail closed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.core.exceptions import DeliveryError, ModeViolation, PermanentDeliveryError
from app.domain.models import ChatMessage, DeliveryResult
from app.integrations.google_chat.auth import AccessTokenSource
from app.notifications._http import (
    DEFAULT_TIMEOUT,
    Sleep,
    is_rate_limited,
    raise_for_delivery_status,
    request_with_retries,
)

logger = logging.getLogger(__name__)

CHAT_API = "https://chat.googleapis.com/v1"
SPACE_RE = re.compile(r"^spaces/[A-Za-z0-9_-]{1,128}$")
THREAD_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_MESSAGE_BYTES = 32_000
HUMAN_FILTER = 'member.type = "HUMAN"'


class MembershipUnverifiable(DeliveryError):
    """Members of a space could not all be enumerated/resolved to emails. Callers MUST treat
    the space as not authorised (fail closed)."""

    code = "CHAT_MEMBERSHIP_UNVERIFIABLE"
    retryable = False


class MemberEmailResolver(Protocol):
    async def resolve(self, user_name: str) -> str | None:
        """``users/{id}`` -> primary email (lower-case) or None if unknown."""
        ...


class NullMemberEmailResolver:
    """Resolves nothing — spaces whose member emails are not in the API response are denied."""

    async def resolve(self, user_name: str) -> str | None:
        return None


class DirectoryMemberEmailResolver:
    """Resolve ``users/{id}`` via Admin SDK Directory ``users.get`` with
    ``viewType=domain_public`` (readable by non-admin domain users).

    OPT-IN ONLY (lead decision: not enabled in Phase 1, least privilege). Requires adding
    ``https://www.googleapis.com/auth/admin.directory.user.readonly`` to the bot's OAuth scopes
    (+ admin approval) and passing this resolver to the factory. Phase 1 default is
    :class:`NullMemberEmailResolver`: spaces whose members lack ``email`` fail closed.

    Only definitive answers are cached (200, 404). Transient failures (429 / rate-limit 403 /
    5xx / 401 / transport) raise a retryable :class:`DeliveryError` and are never cached.
    """

    URL = "https://admin.googleapis.com/admin/directory/v1/users/{key}"

    def __init__(self, http: httpx.AsyncClient, credentials: AccessTokenSource,
                 *, timeout: httpx.Timeout = DEFAULT_TIMEOUT) -> None:
        self._http = http
        self._credentials = credentials
        self._timeout = timeout
        self._cache: dict[str, str | None] = {}

    async def resolve(self, user_name: str) -> str | None:
        if user_name in self._cache:
            return self._cache[user_name]
        user_id = user_name.removeprefix("users/")
        if not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", user_id):
            return None
        token = await self._credentials.get_access_token()
        try:
            resp = await self._http.get(
                self.URL.format(key=quote(user_id, safe="")),
                params={"viewType": "domain_public", "fields": "primaryEmail"},
                headers={"Authorization": f"Bearer {token}"},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            # Transient: never cached; the caller retries on a later run.
            raise DeliveryError("directory lookup transport error") from exc
        if resp.status_code == 200:
            email: str | None = None
            try:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("primaryEmail"), str):
                    email = data["primaryEmail"].strip().lower() or None
            except ValueError:
                email = None
            self._cache[user_name] = email  # definitive
            return email
        if resp.status_code == 404:
            self._cache[user_name] = None  # definitive: no such user
            return None
        if is_rate_limited(resp) or resp.status_code >= 500 or resp.status_code in (401, 408):
            # Transient (quota / server / stale token): NOT cached, retryable.
            raise_for_delivery_status(resp, api="directory.users.get")
        # Other 4xx (e.g. 403 when the optional Directory scope is not granted — the Phase 1
        # default): unresolvable for this call, not cached, space fails closed.
        return None


def request_id_for(idempotency_key: str) -> str:
    """Deterministic UUID requestId derived from the delivery idempotency key."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"orca-ai:chat:{idempotency_key}"))


class GoogleChatSender:
    """Implements :class:`app.domain.ports.ChatSender` (Chat app identity)."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        credentials: AccessTokenSource,
        *,
        external_delivery: bool,
        delivery_enabled: bool,
        resolver: MemberEmailResolver | None = None,
        max_retries: int = 3,
        sleep: Sleep | None = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
        max_members: int = 5000,
    ) -> None:
        self._http = http
        self._credentials = credentials
        # Defence in depth: the adapter itself refuses to post when the operating mode or the
        # master switch forbids external delivery (upstream gates should already suppress).
        self._may_send = external_delivery and delivery_enabled
        self._resolver: MemberEmailResolver = resolver or NullMemberEmailResolver()
        self._max_retries = max_retries
        self._sleep: Sleep = sleep or asyncio.sleep
        self._timeout = timeout
        self._max_members = max_members

    async def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._credentials.get_access_token()}"}

    async def post(self, message: ChatMessage) -> DeliveryResult:
        if not self._may_send:
            raise ModeViolation("external delivery is disabled; Chat post refused")
        if not SPACE_RE.fullmatch(message.space):
            raise PermanentDeliveryError("invalid Chat space name")
        if not message.request_id or len(message.request_id) > 128:
            raise PermanentDeliveryError("invalid Chat requestId")
        body: dict[str, Any] = {"text": message.text}
        if message.cards_v2:
            body["cardsV2"] = list(message.cards_v2)
        params = {"requestId": message.request_id}
        if message.thread_key:
            if not THREAD_KEY_RE.fullmatch(message.thread_key):
                raise PermanentDeliveryError("invalid Chat thread key")
            body["thread"] = {"threadKey": message.thread_key}
            params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        if len(json.dumps(body).encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise PermanentDeliveryError("Chat message exceeds 32,000 bytes")

        async def _call() -> httpx.Response:
            return await self._http.post(
                f"{CHAT_API}/{message.space}/messages",
                params=params, json=body, headers=await self._auth(), timeout=self._timeout,
            )

        # requestId makes create idempotent server-side => 5xx/timeouts are safe to retry.
        resp = await request_with_retries(
            _call, api="chat.spaces.messages.create", max_retries=self._max_retries,
            retry_server_errors=True, sleep=self._sleep,
        )
        name: str | None = None
        try:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("name"), str):
                name = data["name"]
        except ValueError:
            name = None
        logger.info("chat message posted", extra={"space": message.space,
                                                  "provider_message_id": name})
        return DeliveryResult(provider_message_id=name)

    async def list_member_emails(self, space: str) -> frozenset[str]:
        """Emails of all HUMAN members (JOINED *and* INVITED) of ``space``. Raises
        :class:`MembershipUnverifiable` if the full membership cannot be established (group
        members, unresolvable users, too many members)."""
        if not SPACE_RE.fullmatch(space):
            raise PermanentDeliveryError("invalid Chat space name")
        emails: set[str] = set()
        page_token: str | None = None
        seen = 0
        while True:
            params: dict[str, str] = {"pageSize": "1000", "filter": HUMAN_FILTER,
                                      "showGroups": "true"}
            if page_token:
                params["pageToken"] = page_token

            async def _call(p: dict[str, str] = params) -> httpx.Response:
                return await self._http.get(f"{CHAT_API}/{space}/members", params=p,
                                            headers=await self._auth(), timeout=self._timeout)

            resp = await request_with_retries(
                _call, api="chat.spaces.members.list", max_retries=self._max_retries,
                retry_server_errors=True, sleep=self._sleep,
            )
            try:
                data = resp.json()
            except ValueError as exc:
                raise MembershipUnverifiable("unparseable members response") from exc
            for m in data.get("memberships", []) or []:
                seen += 1
                if seen > self._max_members:
                    raise MembershipUnverifiable("space has too many members to verify")
                if m.get("groupMember"):
                    # A Google Group grants access to people we cannot enumerate here.
                    raise MembershipUnverifiable("space contains a Google Group member")
                # Security (finding M4): INVITED members will see the message once they join, so
                # they are authorization-checked like JOINED ones. Only NOT_A_MEMBER is skipped.
                if m.get("state") == "NOT_A_MEMBER":
                    continue
                user = m.get("member") or {}
                if user.get("type", "HUMAN") != "HUMAN":
                    continue
                email = user.get("email")
                if not isinstance(email, str) or "@" not in email:
                    name = user.get("name")
                    email = await self._resolver.resolve(name) if isinstance(name, str) else None
                if not email:
                    raise MembershipUnverifiable("a space member could not be resolved")
                emails.add(email.strip().lower())
            page_token = data.get("nextPageToken") or None
            if not page_token:
                break
        return frozenset(emails)
