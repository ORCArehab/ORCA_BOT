"""Google Workspace Events API v1 adapter (Meet space subscriptions).

* ``POST   /v1/subscriptions`` -> long-running ``Operation`` (``response`` = Subscription)
* ``PATCH  /v1/{subscriptions/X}?updateMask=ttl`` with ``{"ttl": "0s"}`` = renew to max
* ``DELETE /v1/{subscriptions/X}``
* ``GET    /v1/subscriptions?filter=event_types:"..." AND target_resource="..."``
* ``GET    /v1/{operations/X}`` (poll unfinished operations)

Subscriptions use ``payloadOptions.includeResource=false`` (Meet events never carry resource
data anyway); the handler fetches the resource with the Meet REST API.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.core.exceptions import GoogleAPIError
from app.domain.models import SubscriptionInfo
from app.domain.modes import Capabilities
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_common.errors import (
    GoogleConflict,
    GoogleNotFound,
    GooglePermissionDenied,
)
from app.integrations.google_common.guards import require
from app.integrations.google_common.timeutil import parse_rfc3339

logger = logging.getLogger(__name__)

EVENTS_BASE = "https://workspaceevents.googleapis.com/v1"
MEET_EVENT_TYPES: tuple[str, ...] = (
    "google.workspace.meet.conference.v2.started",
    "google.workspace.meet.transcript.v2.fileGenerated",
)
# google.rpc.Code values that can appear in Operation.error
_RPC_ALREADY_EXISTS = 6
_RPC_PERMISSION_DENIED = 7
_RPC_NOT_FOUND = 5


def subscription_from_json(raw: dict[str, Any]) -> SubscriptionInfo:
    return SubscriptionInfo(
        name=str(raw.get("name") or ""),
        target_resource=str(raw.get("targetResource") or ""),
        event_types=tuple(str(t) for t in raw.get("eventTypes") or ()),
        expire_time=parse_rfc3339(raw.get("expireTime")),
        state=raw.get("state") or None,
    )


class GoogleWorkspaceEventsClient:
    """``WorkspaceEventsClient`` implementation."""

    def __init__(
        self,
        api: GoogleApiClient,
        *,
        capabilities: Capabilities | None = None,
        operation_poll_attempts: int = 5,
        operation_poll_delay: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api = api
        self._caps = capabilities
        self._poll_attempts = operation_poll_attempts
        self._poll_delay = operation_poll_delay
        self._sleep = sleep

    async def create_subscription(self, target_resource: str, event_types: Sequence[str],
                                  pubsub_topic: str) -> SubscriptionInfo:
        require(self._caps, "create_subscriptions", "Workspace Events subscription creation")
        if not target_resource.startswith("//meet.googleapis.com/spaces/"):
            raise ValueError("Only Meet space targets are supported")
        if not pubsub_topic.startswith("projects/") or "/topics/" not in pubsub_topic:
            raise ValueError("pubsub_topic must be projects/{project}/topics/{topic}")
        body = {
            "targetResource": target_resource,
            "eventTypes": list(event_types),
            "notificationEndpoint": {"pubsubTopic": pubsub_topic},
            "payloadOptions": {"includeResource": False},
        }
        try:
            op = await self._api.post_json(f"{EVENTS_BASE}/subscriptions", json=body)
            sub = await self._resolve_operation(op)
        except GoogleConflict:
            sub = None
        if sub is None:
            existing = await self.find_subscription(target_resource, event_types)
            if existing is None:
                raise GoogleAPIError("Subscription reported as existing but was not found")
            logger.info("workspace_subscription_already_exists",
                        extra={"subscription": existing.name})
            return existing
        logger.info("workspace_subscription_created", extra={"subscription": sub.name})
        return sub

    async def find_subscription(self, target_resource: str, event_types: Sequence[str]
                                ) -> SubscriptionInfo | None:
        """List subscriptions (filter requires an event type) and match the target."""
        if not event_types:
            return None
        flt = f'event_types:"{event_types[0]}" AND target_resource="{target_resource}"'
        page_token: str | None = None
        for _ in range(50):
            params: dict[str, Any] = {"filter": flt, "pageSize": "100"}
            if page_token:
                params["pageToken"] = page_token
            body = await self._api.get_json(f"{EVENTS_BASE}/subscriptions", params=params)
            for raw in body.get("subscriptions") or []:
                if isinstance(raw, dict) and raw.get("targetResource") == target_resource:
                    return subscription_from_json(raw)
            page_token = body.get("nextPageToken") or None
            if not page_token:
                break
        return None

    async def renew_subscription(self, name: str) -> SubscriptionInfo:
        require(self._caps, "create_subscriptions", "Workspace Events subscription renewal")
        self._check_name(name)
        op = await self._api.patch_json(f"{EVENTS_BASE}/{name}", params={"updateMask": "ttl"},
                                        json={"ttl": "0s"})
        sub = await self._resolve_operation(op)
        if sub is None or not sub.name:
            sub = subscription_from_json(await self._api.get_json(f"{EVENTS_BASE}/{name}"))
        logger.info("workspace_subscription_renewed", extra={"subscription": name})
        return sub

    async def delete_subscription(self, name: str) -> None:
        # Deletion reduces side effects -> allowed in every real mode.
        self._check_name(name)
        try:
            await self._api.delete(f"{EVENTS_BASE}/{name}")
        except GoogleNotFound:
            logger.info("workspace_subscription_already_deleted", extra={"subscription": name})

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _check_name(name: str) -> None:
        if not name.startswith("subscriptions/") or "/" in name.removeprefix("subscriptions/"):
            raise ValueError("invalid subscription name")

    async def _resolve_operation(self, op: dict[str, Any]) -> SubscriptionInfo | None:
        """Return the Subscription from a (possibly unfinished) Operation.

        ``None`` means ALREADY_EXISTS (or done without a resource body): the caller then
        looks the subscription up. Raises on other operation errors.
        """
        for attempt in range(self._poll_attempts + 1):
            if op.get("done"):
                err = op.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    if code == _RPC_ALREADY_EXISTS:
                        return None
                    if code == _RPC_PERMISSION_DENIED:
                        raise GooglePermissionDenied("Workspace Events operation denied")
                    if code == _RPC_NOT_FOUND:
                        raise GoogleNotFound("Workspace Events target not found")
                    raise GoogleAPIError(f"Workspace Events operation failed (code {code})")
                resp = op.get("response")
                if isinstance(resp, dict) and resp.get("name"):
                    return subscription_from_json(resp)
                return None  # done without a resource: caller looks the subscription up
            if "targetResource" in op and "name" in op:  # some responses return the resource
                return subscription_from_json(op)
            name = op.get("name")
            if not isinstance(name, str) or attempt == self._poll_attempts:
                break
            await self._sleep(self._poll_delay * (attempt + 1))
            op = await self._api.get_json(f"{EVENTS_BASE}/{name}")
        raise GoogleAPIError("Workspace Events operation did not complete in time")
