"""Helpers shared by the summary distributor, the organizer notifier and the preview."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.core.config import Settings
from app.domain.enums import DeliveryChannel, DeliveryStatus, Sensitivity
from app.domain.models import CalendarAttendee, MeetingContext
from app.domain.modes import Capabilities

if TYPE_CHECKING:
    from app.database.models import MeetingInstance

ACTOR = "orca-ai:notifications"
FINAL_STATUSES: frozenset[DeliveryStatus] = frozenset(
    {DeliveryStatus.SENT, DeliveryStatus.SUPPRESSED, DeliveryStatus.ABANDONED}
)
ORGANIZER_ONLY = "ORGANIZER_ONLY"
ORGANIZER_AND_INTERNAL_ATTENDEES = "ORGANIZER_AND_INTERNAL_ATTENDEES"
DEFAULT_TIMEZONE = "America/Los_Angeles"


def suppression_reason(settings: Settings, caps: Capabilities, channel: DeliveryChannel
                       ) -> str | None:
    """Why a delivery on ``channel`` must not be sent right now (None => may send).

    Order matters only for the recorded reason; any one condition suppresses.
    """
    if not caps.external_delivery:
        return f"mode {settings.mode.value} does not allow external delivery"
    if not settings.delivery_enabled:
        return "delivery disabled (ORCA_DELIVERY_ENABLED=false)"
    if settings.dry_run:
        return "dry run (ORCA_DRY_RUN=true)"
    if channel == DeliveryChannel.EMAIL and not settings.email_enabled:
        return "email channel disabled (ORCA_EMAIL_ENABLED=false)"
    if channel == DeliveryChannel.CHAT and not settings.chat_enabled:
        return "chat channel disabled (ORCA_CHAT_ENABLED=false)"
    return None


def backoff_at(now: datetime, attempts: int, settings: Settings,
               retry_after_seconds: float | None = None) -> datetime:
    base = max(settings.job_backoff_base_seconds, 1)
    delay = min(base * (2 ** max(attempts - 1, 0)), settings.job_backoff_max_seconds)
    if retry_after_seconds is not None:
        delay = max(delay, retry_after_seconds)
    return now + timedelta(seconds=delay)


def normalize_email(addr: str | None) -> str:
    return (addr or "").strip().lower()


def domain_of(addr: str) -> str:
    return addr.rsplit("@", 1)[1].lower() if addr.count("@") == 1 else ""


def meeting_context(instance: MeetingInstance, participants: Sequence[CalendarAttendee],
                    timezone: str = DEFAULT_TIMEZONE) -> MeetingContext:
    return MeetingContext(
        meeting_instance_id=instance.id,
        title=instance.title or "Untitled meeting",
        start=instance.start_time,
        end=instance.end_time,
        organizer_email=normalize_email(instance.organizer_email),
        attendees=tuple(participants),
        sensitivity=instance.sensitivity or Sensitivity.STANDARD,
        timezone=timezone,
    )


def recap_url(settings: Settings, instance_id: object) -> str:
    """Link to the full recap in the internal API / future Employee Portal (PLACEHOLDER path:
    the review API, which enforces per-meeting authorization)."""
    return f"{settings.public_base_url.rstrip('/')}/api/v1/meetings/{instance_id}/summary"


def safe_transcript_url(url: str | None) -> str | None:
    """Only Google Docs/Drive HTTPS links (from Google APIs, trusted) are ever linked."""
    if not url:
        return None
    allowed = ("https://docs.google.com/", "https://drive.google.com/")
    return url if url.startswith(allowed) else None
