"""``POST /chat/events`` — Google Chat app interaction endpoint (Phase 1: minimal, no org data).

Security:
* Every request's ``Authorization: Bearer`` token is verified by the A6 request verifier
  (``container.request_verifier.verify_chat_request``) BEFORE the body is parsed; failure => 401.
* Body size is bounded; message text is never logged.
* Phase 1 never retrieves meetings/summaries: MESSAGE events get a safe "not yet available"
  (or help) reply from :mod:`app.notifications.chat_commands`.

Event formats (developers.google.com, Dec 2026):
* Classic Chat app events: top-level ``type`` in {ADDED_TO_SPACE, MESSAGE, REMOVED_FROM_SPACE,
  CARD_CLICKED, APP_COMMAND, ...}; synchronous reply = a Chat ``Message`` JSON (``{"text": …}``).
* Google Workspace add-on Chat apps (default for apps created since mid-2025): top-level
  ``chat`` object with ``messagePayload`` / ``addedToSpacePayload`` / ``removedFromSpacePayload``
  …; reply = ``{"hostAppDataAction": {"chatDataAction": {"createMessageAction": {"message": …}}}}``.
Both are accepted; the reply uses the format of the request.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.exceptions import AuthenticationError
from app.notifications.chat_commands import (
    HELP_TEXT,
    ChatCommandRegistry,
    ChatRequestContext,
    default_registry,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["chat-app"])

MAX_BODY_BYTES = 256 * 1024
_registry: ChatCommandRegistry = default_registry()

WELCOME_TEXT = (
    "Thanks for adding ORCA AI. I post approved meeting recaps only in spaces an administrator "
    "has authorized, and only when everyone in the space may see that meeting. " + HELP_TEXT
)


def _reply(text: str, *, addon: bool) -> dict[str, Any]:
    message = {"text": text}
    if addon:
        return {"hostAppDataAction": {"chatDataAction": {"createMessageAction": {
            "message": message}}}}
    return message


def _normalize(event: dict[str, Any]) -> tuple[str, dict[str, Any], bool]:
    """-> (event_type, {message, user, space}, is_addon_format)."""
    chat = event.get("chat")
    if isinstance(chat, dict):
        mapping = {
            "messagePayload": "MESSAGE",
            "addedToSpacePayload": "ADDED_TO_SPACE",
            "removedFromSpacePayload": "REMOVED_FROM_SPACE",
            "appCommandPayload": "APP_COMMAND",
            "buttonClickedPayload": "CARD_CLICKED",
        }
        for key, etype in mapping.items():
            payload = chat.get(key)
            if isinstance(payload, dict):
                return etype, {
                    "message": payload.get("message") or {},
                    "space": payload.get("space") or {},
                    "user": chat.get("user") or {},
                }, True
        return "UNKNOWN", {"user": chat.get("user") or {}}, True
    etype = str(event.get("type") or "UNKNOWN")
    return etype, {
        "message": event.get("message") or {},
        "space": event.get("space") or {},
        "user": event.get("user") or {},
    }, False


@router.post("/chat/events")
async def chat_events(request: Request) -> JSONResponse:
    container = request.app.state.container
    try:
        await container.request_verifier.verify_chat_request(
            request.headers.get("authorization"))
    except AuthenticationError:
        logger.warning("chat event rejected: bearer verification failed")
        return JSONResponse({"error": "unauthenticated"}, status_code=401)

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        event = json.loads(raw or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not isinstance(event, dict):
        return JSONResponse({"error": "invalid event"}, status_code=400)

    etype, parts, addon = _normalize(event)
    space = parts.get("space") or {}
    user = parts.get("user") or {}
    logger.info("chat event", extra={"event_type": etype,
                                     "space_type": space.get("spaceType") or space.get("type")})

    if etype == "ADDED_TO_SPACE":
        return JSONResponse(_reply(WELCOME_TEXT, addon=addon))
    if etype == "REMOVED_FROM_SPACE":
        return JSONResponse({})  # no reply possible; nothing stored in Phase 1
    if etype in ("MESSAGE", "APP_COMMAND"):
        message = parts.get("message") or {}
        text = message.get("argumentText") or message.get("text") or ""
        clock = getattr(container, "clock", None)
        now = clock.now() if clock is not None else datetime.now(UTC)
        email = user.get("email") if isinstance(user.get("email"), str) else None
        ctx = ChatRequestContext(
            user_email=email.lower() if email else None,
            user_name=user.get("name") if isinstance(user.get("name"), str) else None,
            space_name=space.get("name") if isinstance(space.get("name"), str) else None,
            space_type=space.get("spaceType") or space.get("type"),
            today=now.date(),
        )
        reply = await _registry.dispatch(str(text), ctx)
        return JSONResponse(_reply(reply.text, addon=addon))
    return JSONResponse({})
