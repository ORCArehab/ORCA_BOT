"""Directory adapters (``app.domain.ports.Directory``).

Phase 1 ships :class:`MockDirectory` (synthetic users, programmable for tests). The future
**Employee Portal** adapter (or a Google Admin SDK Directory adapter) must implement the same
port and follow these rules:

* ``get_user(email)`` is keyed by the *normalized* (lower-cased, stripped) primary e-mail and
  must also resolve aliases to the primary identity (otherwise an alias could bypass the
  ``active`` check).
* ``active`` must reflect suspension/termination within minutes (cache TTL ≤ 5 minutes);
  access decisions treat ``active=False`` as an immediate deny, so stale caches extend access
  of terminated staff.
* Roles map from the portal's groups to :class:`app.domain.enums.Role`; unknown groups are
  ignored (never mapped to ADMIN/IT/HR by default).
* Lookup failures must raise (``ExternalServiceError``) rather than return ``None``:
  ``None`` means "not in the directory", which some policy checks treat more leniently than
  an error.
* The adapter must not expose PHI/HR attributes beyond what the policy needs
  (minimum necessary): email, display name, active flag, roles, department.
"""

from __future__ import annotations

from collections.abc import Iterable

from app.domain.enums import Role
from app.domain.models import DirectoryUser


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


# Synthetic people only (see docs/ARCHITECTURE.md §10).
SYNTHETIC_USERS: tuple[DirectoryUser, ...] = (
    DirectoryUser(email="alex.rivera@orcarehab.com", display_name="Alex Rivera",
                  roles=frozenset({Role.EMPLOYEE}), department="Operations"),
    DirectoryUser(email="jordan.lee@orcarehab.com", display_name="Jordan Lee",
                  roles=frozenset({Role.EMPLOYEE, Role.PROVIDER}), department="Clinical"),
    DirectoryUser(email="sam.patel@orcarehab.com", display_name="Sam Patel",
                  roles=frozenset({Role.EMPLOYEE, Role.SCRIBE}), department="Clinical"),
    DirectoryUser(email="casey.nguyen@orcarehab.com", display_name="Casey Nguyen",
                  roles=frozenset({Role.EMPLOYEE, Role.HR}), department="People"),
    DirectoryUser(email="morgan.diaz@orcarehab.com", display_name="Morgan Diaz",
                  roles=frozenset({Role.EMPLOYEE, Role.ADMIN}), department="Administration"),
    DirectoryUser(email="taylor.kim@orcarehab.com", display_name="Taylor Kim",
                  roles=frozenset({Role.EMPLOYEE, Role.IT}), department="IT"),
    DirectoryUser(email="riley.former@orcarehab.com", display_name="Riley Former",
                  active=False, roles=frozenset({Role.EMPLOYEE}), department="Operations"),
)


class MockDirectory:
    """In-memory synthetic directory. Programmable for tests (add/deactivate/remove)."""

    def __init__(self, users: Iterable[DirectoryUser] | None = None) -> None:
        self._users: dict[str, DirectoryUser] = {}
        for user in SYNTHETIC_USERS if users is None else users:
            self.add_user(user)

    async def get_user(self, email: str) -> DirectoryUser | None:
        return self._users.get(normalize_email(email))

    # -- programming helpers --------------------------------------------------------------

    def add_user(self, user: DirectoryUser) -> None:
        key = normalize_email(user.email)
        self._users[key] = user.model_copy(update={"email": key})

    def set_active(self, email: str, active: bool) -> None:
        key = normalize_email(email)
        user = self._users.get(key)
        if user is None:
            raise KeyError(key)
        self._users[key] = user.model_copy(update={"active": active})

    def set_roles(self, email: str, roles: Iterable[Role]) -> None:
        key = normalize_email(email)
        user = self._users.get(key)
        if user is None:
            raise KeyError(key)
        self._users[key] = user.model_copy(update={"roles": frozenset(roles)})

    def remove_user(self, email: str) -> None:
        self._users.pop(normalize_email(email), None)

    def all_users(self) -> tuple[DirectoryUser, ...]:
        return tuple(self._users.values())
