"""Google Calendar API v3 adapter for the bot's own calendar.

Endpoints (https://developers.google.com/workspace/calendar/api/v3/reference):

* ``GET  /calendars/{calendarId}/events`` (events.list; syncToken / singleEvents / timeMin)
* ``GET  /calendars/{calendarId}/events/{eventId}`` (events.get)
* ``PATCH /calendars/{calendarId}/events/{eventId}?sendUpdates=none`` (events.patch)
* ``POST /calendars/{calendarId}/events/watch`` (events.watch) and ``POST /channels/stop``
"""

from __future__ import annotations

import copy
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from app.domain.enums import AttendeeResponse
from app.domain.models import CalendarEvent, CalendarSyncResult, WatchChannel
from app.domain.modes import Capabilities
from app.domain.ports import Clock
from app.integrations.google_calendar.normalize import normalize_event
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.google_common.errors import (
    GoogleGone,
    GoogleNotFound,
    GooglePreconditionFailed,
)
from app.integrations.google_common.guards import require
from app.integrations.google_common.timeutil import format_rfc3339

logger = logging.getLogger(__name__)

CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
MAX_PAGES = 200  # safety valve: 200 * 250 events


class BotAttendeeMissing(GooglePreconditionFailed):
    """The bot is not an attendee of the event (cannot respond)."""

    code = "BOT_NOT_ATTENDEE"
    retryable = False


class GoogleCalendarClient:
    """``CalendarClient`` implementation (bot user OAuth)."""

    def __init__(
        self,
        api: GoogleApiClient,
        *,
        bot_email: str,
        clock: Clock,
        calendar_id: str = "primary",
        capabilities: Capabilities | None = None,
        full_sync_lookback: timedelta = timedelta(days=7),
        page_size: int = 250,
    ) -> None:
        self._api = api
        self._bot_email = bot_email.lower()
        self._clock = clock
        self._calendar_id = calendar_id
        self._caps = capabilities
        self._lookback = full_sync_lookback
        self._page_size = page_size

    @property
    def _events_url(self) -> str:
        return f"{CALENDAR_BASE}/calendars/{quote(self._calendar_id, safe='')}/events"

    def _event_url(self, event_id: str) -> str:
        return f"{self._events_url}/{quote(event_id, safe='')}"

    # ------------------------------------------------------------------ sync
    async def sync(self, sync_token: str | None) -> CalendarSyncResult:
        if sync_token:
            try:
                return await self._list(sync_token=sync_token)
            except GoogleGone:
                logger.warning("calendar_sync_token_invalidated_full_resync")
                result = await self._list(sync_token=None)
                return CalendarSyncResult(events=result.events,
                                          next_sync_token=result.next_sync_token,
                                          full_sync_performed=True)
        result = await self._list(sync_token=None)
        return CalendarSyncResult(events=result.events, next_sync_token=result.next_sync_token,
                                  full_sync_performed=True)

    async def _list(self, *, sync_token: str | None) -> CalendarSyncResult:
        base: dict[str, Any] = {"singleEvents": "true", "maxResults": str(self._page_size)}
        if sync_token:
            # syncToken cannot be combined with timeMin/timeMax/orderBy/q/updatedMin.
            base["syncToken"] = sync_token
        else:
            base["timeMin"] = format_rfc3339(self._clock.now() - self._lookback)
            base["showDeleted"] = "false"
        events: dict[str, CalendarEvent] = {}
        page_token: str | None = None
        next_sync: str | None = None
        for _ in range(MAX_PAGES):
            params = dict(base)
            if page_token:
                params["pageToken"] = page_token
            body = await self._api.get_json(self._events_url, params=params)
            for item in body.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    ev = normalize_event(item, bot_email=self._bot_email)
                    events[ev.event_id] = ev  # later pages win (latest state)
            page_token = body.get("nextPageToken") or None
            if not page_token:
                next_sync = body.get("nextSyncToken") or None
                break
        else:
            logger.error("calendar_sync_page_limit_reached")
        logger.info("calendar_sync_done",
                    extra={"events": len(events), "incremental": bool(sync_token)})
        return CalendarSyncResult(events=tuple(events.values()), next_sync_token=next_sync)

    # ------------------------------------------------------------------ get
    async def _get_raw(self, event_id: str) -> dict[str, Any] | None:
        try:
            return await self._api.get_json(self._event_url(event_id))
        except (GoogleNotFound, GoogleGone):
            return None

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        raw = await self._get_raw(event_id)
        return normalize_event(raw, bot_email=self._bot_email) if raw else None

    # ------------------------------------------------------------------ respond
    async def respond(self, event_id: str, response: AttendeeResponse) -> None:
        """Patch ONLY the bot attendee's responseStatus; all other attendees kept verbatim.

        ``events.patch`` replaces the whole ``attendees`` array, so we GET the event, copy
        the array unchanged except for our own entry and PATCH it back with ``If-Match: etag``
        (one retry on 412). ``sendUpdates=none`` => no emails to anyone.
        """
        require(self._caps, "modify_calendar", "Calendar respond")
        for attempt in (1, 2):
            raw = await self._get_raw(event_id)
            if raw is None:
                raise GoogleNotFound("Calendar event not found")
            attendees = raw.get("attendees") or []
            new_attendees: list[dict[str, Any]] = []
            found = False
            changed = False
            for a in attendees:
                entry = copy.deepcopy(a) if isinstance(a, dict) else a
                if isinstance(entry, dict) and (
                    entry.get("self") or str(entry.get("email", "")).lower() == self._bot_email
                ):
                    found = True
                    if entry.get("responseStatus") != response.value:
                        entry["responseStatus"] = response.value
                        changed = True
                new_attendees.append(entry)
            if not found:
                raise BotAttendeeMissing("Bot is not an attendee of this event")
            if not changed:
                logger.info("calendar_respond_noop", extra={"response": response.value})
                return
            headers = {"If-Match": str(raw["etag"])} if raw.get("etag") else None
            try:
                await self._api.patch_json(
                    self._event_url(event_id),
                    params={"sendUpdates": "none"},
                    json={"attendees": new_attendees},
                    headers=headers,
                )
            except GooglePreconditionFailed:
                if attempt == 2:
                    raise
                logger.info("calendar_respond_etag_conflict_retry")
                continue
            logger.info("calendar_responded", extra={"response": response.value})
            return

    # ------------------------------------------------------------------ push channels
    async def watch(self, channel_id: str, token: str, address: str, ttl_seconds: int
                    ) -> WatchChannel:
        require(self._caps, "modify_calendar", "Calendar watch channel creation")
        if not address.startswith("https://"):
            raise ValueError("Calendar push address must be HTTPS")
        body = await self._api.post_json(
            f"{self._events_url}/watch",
            json={
                "id": channel_id,
                "type": "web_hook",
                "address": address,
                "token": token,
                "params": {"ttl": str(int(ttl_seconds))},
            },
        )
        expiration: datetime | None = None
        raw_exp = body.get("expiration")
        if raw_exp is not None:
            try:
                expiration = datetime.fromtimestamp(int(raw_exp) / 1000, tz=UTC)
            except (TypeError, ValueError):
                expiration = None
        logger.info("calendar_watch_created", extra={"channel_id": channel_id})
        return WatchChannel(channel_id=str(body.get("id") or channel_id),
                            resource_id=str(body.get("resourceId") or ""),
                            expiration=expiration)

    async def stop_channel(self, channel_id: str, resource_id: str) -> None:
        # Stopping is cleanup (reduces side effects), so it is allowed in every real mode.
        try:
            await self._api.request("POST", f"{CALENDAR_BASE}/channels/stop",
                                    json={"id": channel_id, "resourceId": resource_id})
        except GoogleNotFound:
            logger.info("calendar_channel_already_stopped", extra={"channel_id": channel_id})
