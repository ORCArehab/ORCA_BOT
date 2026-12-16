"""Role-based access helpers (organization-level roles).

Organization roles are *coarse*: they never grant access to meeting **content** on their
own. Per-meeting content access is decided by
:meth:`app.permissions.policy.DefaultMeetingPolicy.check_meeting_access`.

Role capabilities (operational, not content):

=========  ==============================================================================
Role       Operational capabilities
=========  ==============================================================================
ADMIN      MANAGE any meeting (status, retry); view/approve STANDARD summaries (pilot
           reviewer); NO content of CONFIDENTIAL/HR/CLINICAL meetings without a grant.
IT         MANAGE any meeting (status, retry). No summary content without a grant.
HR         None beyond EMPLOYEE. HR staff see HR meetings only as organizer/explicit grant.
PROVIDER   None beyond EMPLOYEE.
SCRIBE     None beyond EMPLOYEE.
EMPLOYEE   Default.
=========  ==============================================================================
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from app.core.exceptions import AuthorizationError
from app.domain.enums import Role
from app.domain.models import Principal

OPERATOR_ROLES: Final[frozenset[Role]] = frozenset({Role.ADMIN, Role.IT})
REVIEWER_ROLES: Final[frozenset[Role]] = frozenset({Role.ADMIN})


def has_any_role(principal: Principal, roles: Iterable[Role]) -> bool:
    return bool(principal.roles & frozenset(roles))


def is_operator(principal: Principal) -> bool:
    """ADMIN or IT: may view processing status and retry jobs (never implies content)."""
    return has_any_role(principal, OPERATOR_ROLES)


def require_roles(principal: Principal, *roles: Role) -> None:
    """Raise AuthorizationError unless the principal holds at least one of ``roles``."""
    if not roles or not has_any_role(principal, roles):
        raise AuthorizationError("Insufficient role")


def parse_roles(raw: str) -> frozenset[Role]:
    """Parse ``"ADMIN,IT"`` into roles; unknown names raise ValueError."""
    roles: set[Role] = set()
    for part in raw.split(","):
        name = part.strip().upper()
        if name:
            roles.add(Role(name))
    return frozenset(roles)
