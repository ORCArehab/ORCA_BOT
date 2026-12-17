"""Default meeting policy (``app.domain.ports.MeetingPolicy``).

Design principles
-----------------
* **Deny by default.** Every decision returns an explicit allow with a reason, otherwise deny.
* **Trusted inputs only.** Recipients and participants come from application data
  (calendar via the meetings service / DB), never from AI output. ``authorize_recipients``
  re-validates every candidate against the trusted ``MeetingContext``; an AI-suggested
  address that is not the organizer / a participant is denied.
* **Never external.** External addresses (exact domain match against
  ``settings.all_internal_domains``) are never recipients or viewers.
* **Sensitivity narrows access.** HR and CLINICAL meetings: organizer + explicit grants only.
  Organization roles (ADMIN/IT/HR) never grant content access to them.
* **Directory is authoritative for liveness.** Inactive directory users are denied
  everything, including as organizer.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Final
from uuid import UUID

from app.core.config import Settings
from app.domain.enums import (
    ConferencePlatform,
    DeliveryChannel,
    Environment,
    MeetingPermission,
    OperatingMode,
    Role,
    Sensitivity,
    SkipReason,
)
from app.domain.models import (
    CalendarAttendee,
    CalendarEvent,
    DirectoryUser,
    MeetingContext,
    PolicyDecision,
    Principal,
    Recipient,
    RecipientDecision,
)
from app.domain.modes import capabilities_for
from app.domain.ports import Directory, UnitOfWorkFactory
from app.permissions.directory import normalize_email

if TYPE_CHECKING:
    from app.database.models import MeetingInstance

logger = logging.getLogger(__name__)

GrantsLookup = Callable[[UUID, str], Awaitable[frozenset[MeetingPermission]]]
SpaceMemberResolver = Callable[[str], Awaitable[frozenset[str]]]

RECIPIENT_POLICY_ORGANIZER_ONLY: Final = "ORGANIZER_ONLY"
RECIPIENT_POLICY_ORGANIZER_AND_INTERNAL: Final = "ORGANIZER_AND_INTERNAL_ATTENDEES"
VALID_RECIPIENT_POLICIES: Final = frozenset(
    {RECIPIENT_POLICY_ORGANIZER_ONLY, RECIPIENT_POLICY_ORGANIZER_AND_INTERNAL}
)

RESTRICTED_SENSITIVITIES: Final = frozenset({Sensitivity.HR, Sensitivity.CLINICAL})

# Keyword → category. Keywords from settings.sensitive_title_keywords that are not listed
# here are treated as CONFIDENTIAL (fail towards *more* restriction).
_CLINICAL_KEYWORDS: Final = frozenset(
    {"patient", "patients", "phi", "clinical", "diagnosis", "treatment plan", "case review",
     "plan of care", "medical record", "chart review", "ehr", "emr"}
)
_HR_KEYWORDS: Final = frozenset(
    {"hr", "human resources", "disciplinary", "discipline", "termination", "performance review",
     "performance improvement", "pip", "compensation", "payroll", "grievance", "harassment",
     "employee relations", "accommodation", "leave of absence", "fmla", "benefits review"}
)
_CONFIDENTIAL_KEYWORDS: Final = frozenset(
    {"legal", "investigation", "confidential", "privileged", "attorney", "board",
     "litigation", "merger", "acquisition", "audit committee"}
)

_EMAIL_RE: Final = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+$")
_SPACE_RE: Final = re.compile(r"^spaces/[A-Za-z0-9_\-]+$")


def _keyword_regex(keyword: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in keyword.lower().split()]
    return re.compile(r"(?<![a-z0-9])" + r"[\s\-_/]+".join(words) + r"(?![a-z0-9])")


def _deny(reason: str, code: str | None = None) -> PolicyDecision:
    return PolicyDecision(allowed=False, reason=reason, code=code)


def _allow(reason: str) -> PolicyDecision:
    return PolicyDecision(allowed=True, reason=reason)


class DefaultMeetingPolicy:
    """Default ``MeetingPolicy`` implementation."""

    def __init__(
        self,
        settings: Settings,
        directory: Directory,
        *,
        uow_factory: UnitOfWorkFactory | None = None,
        grants_lookup: GrantsLookup | None = None,
        space_member_resolver: SpaceMemberResolver | None = None,
        strict_unknown_principals: bool | None = None,
    ) -> None:
        self._settings = settings
        # F10: outside local/test, a principal UNKNOWN to the directory gets no role-based
        # or explicit-grant access (fail closed); only the organizer / calendar-participant
        # paths remain, which are backed by Google calendar data and Google SSO liveness.
        self._strict_unknown = (
            settings.environment not in (Environment.LOCAL, Environment.TEST)
            if strict_unknown_principals is None else strict_unknown_principals
        )
        self._directory = directory
        self._uow_factory = uow_factory
        self._grants_lookup = grants_lookup
        self._space_member_resolver = space_member_resolver
        self._internal_domains = frozenset(d.strip().lower().rstrip(".")
                                           for d in settings.all_internal_domains if d.strip())
        self._bot_email = normalize_email(settings.bot_email)
        self._keyword_rules = self._build_keyword_rules(settings.sensitive_title_keywords)
        policy = (settings.recipient_policy or "").strip().upper()
        if policy not in VALID_RECIPIENT_POLICIES:
            logger.error("unknown recipient policy; falling back to ORGANIZER_ONLY",
                         extra={"recipient_policy": policy})
            policy = RECIPIENT_POLICY_ORGANIZER_ONLY
        self._recipient_policy = policy

    # -- wiring ---------------------------------------------------------------------------------

    def attach_space_member_resolver(self, resolver: SpaceMemberResolver) -> None:
        """Wire ``ChatSender.list_member_emails`` after notifications are built (the
        notifications factory needs the policy first, hence late binding)."""
        self._space_member_resolver = resolver

    # -- identity -------------------------------------------------------------------------------

    def is_internal(self, email: str) -> bool:
        """Exact, case-insensitive domain match. Subdomains and lookalikes are external
        unless explicitly listed in ``internal_domains``."""
        if not isinstance(email, str):
            return False
        candidate = email.strip()
        if not candidate or not _EMAIL_RE.match(candidate) or candidate.count("@") != 1:
            return False
        local, domain = candidate.rsplit("@", 1)
        if not local or not domain.isascii():
            return False
        return domain.lower().rstrip(".") in self._internal_domains

    # -- classification -------------------------------------------------------------------------

    @staticmethod
    def _build_keyword_rules(
        configured: Sequence[str],
    ) -> tuple[tuple[re.Pattern[str], Sensitivity], ...]:
        rules: list[tuple[re.Pattern[str], Sensitivity]] = []
        seen: set[str] = set()
        all_keywords = [*configured, *_CLINICAL_KEYWORDS, *_HR_KEYWORDS, *_CONFIDENTIAL_KEYWORDS]
        for raw in all_keywords:
            kw = raw.strip().lower()
            if not kw or kw in seen:
                continue
            seen.add(kw)
            if kw in _CLINICAL_KEYWORDS:
                category = Sensitivity.CLINICAL
            elif kw in _HR_KEYWORDS:
                category = Sensitivity.HR
            else:
                category = Sensitivity.CONFIDENTIAL
            rules.append((_keyword_regex(kw), category))
        return tuple(rules)

    def classify_sensitivity(self, event: CalendarEvent) -> Sensitivity:
        """Title keywords → CLINICAL > HR > CONFIDENTIAL > STANDARD (most restrictive wins)."""
        title = (event.summary or "").lower()
        if not title:
            return Sensitivity.STANDARD
        found = {category for pattern, category in self._keyword_rules if pattern.search(title)}
        for level in (Sensitivity.CLINICAL, Sensitivity.HR, Sensitivity.CONFIDENTIAL):
            if level in found:
                return level
        return Sensitivity.STANDARD

    # -- invitations ----------------------------------------------------------------------------

    async def evaluate_invitation(self, event: CalendarEvent) -> PolicyDecision:
        settings = self._settings
        if not self._bot_is_attendee(event):
            return _deny("Bot is not an attendee of this event", SkipReason.POLICY_DENIED)

        organizer = normalize_email(event.organizer_email or "")
        if not organizer or not self.is_internal(organizer):
            return _deny("Organizer is missing or external", SkipReason.EXTERNAL_ORGANIZER)
        if organizer == self._bot_email:
            return _deny("Bot-organized events are not processed", SkipReason.POLICY_DENIED)

        user = await self._directory.get_user(organizer)
        if user is not None and not user.active:
            return _deny("Organizer is inactive in the directory", SkipReason.POLICY_DENIED)

        # Development real-data guard: outside PRODUCTION only synthetic meetings, unless
        # explicitly allowed AND running a PILOT (which itself requires an allowlist).
        if settings.mode != OperatingMode.PRODUCTION and not event.is_synthetic:
            real_allowed = settings.allow_real_meeting_data and settings.mode == OperatingMode.PILOT
            if not real_allowed:
                return _deny("Non-synthetic meeting refused outside PRODUCTION",
                             SkipReason.REAL_DATA_BLOCKED)

        if capabilities_for(settings.mode).restrict_to_pilot_allowlist:
            allowlist = {normalize_email(e) for e in settings.pilot_organizer_allowlist}
            if organizer not in allowlist:
                return _deny("Organizer is not in the pilot allowlist",
                             SkipReason.NOT_IN_PILOT_ALLOWLIST)

        if not self._has_meet_conference(event) and not self._dialable_ringcentral_video(event):
            return _deny("Event has no Google Meet conference (or dialable RingCentral Video)",
                         SkipReason.NO_CONFERENCE)

        return _allow("Invitation accepted by policy")

    def _bot_is_attendee(self, event: CalendarEvent) -> bool:
        return any(
            a.is_self or normalize_email(a.email) == self._bot_email for a in event.attendees
        )

    def _dialable_ringcentral_video(self, event: CalendarEvent) -> bool:
        """RingCentral Video is reachable only by phone: accept it only while phone dial-in is
        on (the same gate as ``phone_handlers.phone_enabled``) and the invite is dialable."""
        settings = self._settings
        phone_on = capabilities_for(settings.mode).join_by_phone and (
            settings.phone_dialin_enabled or settings.mode == OperatingMode.MOCK)
        return bool(phone_on and event.conference_platform == ConferencePlatform.RINGCENTRAL_VIDEO
                    and event.dial_in_number)

    @staticmethod
    def _has_meet_conference(event: CalendarEvent) -> bool:
        if event.meet_space_name or event.meeting_code:
            return True
        uri = (event.meet_uri or "").strip().lower()
        return uri.startswith("https://meet.google.com/")

    # -- recipients -----------------------------------------------------------------------------

    async def authorize_recipients(
        self, context: MeetingContext, candidates: Sequence[Recipient]
    ) -> Sequence[RecipientDecision]:
        decisions: list[RecipientDecision] = []
        seen: set[tuple[DeliveryChannel, str]] = set()
        for recipient in candidates:
            key = (recipient.channel, recipient.address.strip().lower())
            if key in seen:
                decisions.append(RecipientDecision(recipient=recipient, allowed=False,
                                                   reason="Duplicate recipient"))
                continue
            seen.add(key)
            try:
                if recipient.channel == DeliveryChannel.EMAIL:
                    allowed, reason = await self._authorize_person(context, recipient.address)
                elif recipient.channel == DeliveryChannel.CHAT:
                    allowed, reason = await self._authorize_space(context, recipient.address)
                else:  # pragma: no cover - enum is closed
                    allowed, reason = False, "Unsupported channel"
            except Exception as exc:  # fail closed
                logger.error("recipient authorization error",
                             extra={"error_type": type(exc).__name__})
                allowed, reason = False, "Authorization check failed"
            decisions.append(RecipientDecision(recipient=recipient, allowed=allowed,
                                               reason=reason))
        return decisions

    def _participant_emails(self, attendees: Sequence[CalendarAttendee]) -> frozenset[str]:
        return frozenset(
            normalize_email(a.email) for a in attendees
            if not a.resource and normalize_email(a.email) != self._bot_email
        )

    async def _authorize_person(self, context: MeetingContext, address: str
                                ) -> tuple[bool, str]:
        email = normalize_email(address)
        if not self.is_internal(email):
            return False, "External recipients are never allowed"
        if email == self._bot_email:
            return False, "The bot account is not a recipient"
        organizer = normalize_email(context.organizer_email)
        if not self.is_internal(organizer):
            return False, "Meeting organizer is not internal"
        user = await self._directory.get_user(email)
        if user is not None and not user.active:
            return False, "Recipient is inactive in the directory"

        if email != organizer:
            if context.sensitivity in RESTRICTED_SENSITIVITIES:
                return False, f"{context.sensitivity} meeting: organizer only"
            if self._recipient_policy != RECIPIENT_POLICY_ORGANIZER_AND_INTERNAL:
                return False, "Recipient policy is organizer-only"
            if email not in self._participant_emails(context.attendees):
                return False, "Recipient is not a meeting participant"

        if capabilities_for(self._settings.mode).restrict_to_pilot_allowlist:
            pilot = {normalize_email(e) for e in (
                self._settings.pilot_recipient_allowlist
                or self._settings.pilot_organizer_allowlist
            )}
            if email not in pilot:
                return False, "Recipient is not in the pilot recipient allowlist"
        return True, "Organizer" if email == organizer else "Internal meeting participant"

    async def _authorize_space(self, context: MeetingContext, space: str) -> tuple[bool, str]:
        name = space.strip()
        if not _SPACE_RE.match(name):
            return False, "Malformed Chat space name"
        if context.sensitivity in RESTRICTED_SENSITIVITIES:
            return False, f"{context.sensitivity} meeting: Chat spaces not allowed"
        if name not in {s.strip() for s in self._settings.chat_space_allowlist}:
            return False, "Chat space is not allowlisted"
        if self._space_member_resolver is None:
            return False, "Chat space membership cannot be verified"
        members = await self._space_member_resolver(name)
        if not members:
            return False, "Chat space membership is empty or unknown"
        denied = 0
        for member in members:
            ok, _ = await self._authorize_person(context, member)
            if not ok:
                denied += 1
        if denied:
            return False, f"{denied} Chat space member(s) not authorized for this meeting"
        return True, "Allowlisted space; all members authorized"

    # -- per-meeting access ---------------------------------------------------------------------

    async def check_meeting_access(
        self,
        principal: Principal,
        instance: MeetingInstance,
        participants: Sequence[CalendarAttendee],
        permission: MeetingPermission,
    ) -> PolicyDecision:
        email = normalize_email(principal.email)
        if not self.is_internal(email):
            return _deny("External principals have no access", "EXTERNAL_PRINCIPAL")
        if email == self._bot_email:
            return _deny("The bot account is not a human principal", "BOT_PRINCIPAL")
        if getattr(instance, "deleted_at", None) is not None:
            return _deny("Meeting has been deleted", "DELETED")

        user: DirectoryUser | None = await self._directory.get_user(email)
        if user is not None and not user.active:
            return _deny("Principal is inactive in the directory", "INACTIVE")

        sensitivity = Sensitivity(instance.sensitivity)
        organizer = normalize_email(instance.organizer_email or "")
        if organizer and email == organizer:
            return _allow("Organizer")

        unknown_strict = user is None and self._strict_unknown
        grants = frozenset() if unknown_strict else await self._explicit_grants(
            instance.id, email)
        if permission in grants:
            return _allow("Explicit grant")

        # Unknown principals in deployed environments get no role-based access at all.
        # (Principal roles come from the directory via get_principal; the debug-header role
        # override exists only in local/test.)
        roles: frozenset[Role] = frozenset() if unknown_strict else principal.roles
        if permission == MeetingPermission.MANAGE:
            if roles & {Role.ADMIN, Role.IT}:
                return _allow("Operator role (status/retry only)")
            return _deny("MANAGE requires organizer, explicit grant, ADMIN or IT", "NO_MANAGE")

        if permission == MeetingPermission.VIEW_TRANSCRIPT:
            return _deny("Transcript access is organizer/explicit-grant only", "NO_TRANSCRIPT")

        if sensitivity in RESTRICTED_SENSITIVITIES:
            return _deny(f"{sensitivity} meeting: organizer and explicit grants only",
                         "RESTRICTED_SENSITIVITY")

        is_participant = email in self._participant_emails(participants)
        if permission == MeetingPermission.VIEW_SUMMARY:
            if is_participant:
                return _allow("Internal meeting participant")
            if sensitivity == Sensitivity.STANDARD and Role.ADMIN in roles:
                return _allow("ADMIN reviewer (STANDARD meeting)")
            return _deny("Not a participant of this meeting", "NOT_PARTICIPANT")

        if permission == MeetingPermission.APPROVE_SUMMARY:
            if sensitivity == Sensitivity.STANDARD and Role.ADMIN in roles:
                return _allow("ADMIN reviewer (STANDARD meeting)")
            return _deny("Approval requires organizer, explicit grant or ADMIN (STANDARD)",
                         "NO_APPROVE")

        return _deny("Permission not granted", "DENIED")  # pragma: no cover

    async def _explicit_grants(self, instance_id: UUID, email: str
                               ) -> frozenset[MeetingPermission]:
        if self._grants_lookup is not None:
            return await self._grants_lookup(instance_id, email)
        if self._uow_factory is None:
            return frozenset()
        async with self._uow_factory() as uow:
            return await uow.meetings.list_explicit_permissions(instance_id, email)
