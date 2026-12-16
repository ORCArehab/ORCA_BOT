"""Defence-in-depth operating-mode guards for real Google adapters.

The orchestration layer already consults ``Capabilities`` before acting; the adapters check
again so a bug upstream can never turn into a real side effect in READ_ONLY/PREVIEW.
"""

from __future__ import annotations

import logging

from app.core.exceptions import ModeViolation
from app.domain.modes import Capabilities

logger = logging.getLogger(__name__)


def require(capabilities: Capabilities | None, flag: str, action: str) -> None:
    """Raise ``ModeViolation`` unless ``capabilities.<flag>`` is True.

    ``capabilities=None`` means "no guard configured" and is only used by unit tests of the
    raw adapters; the factory always passes the mode's capabilities.
    """
    if capabilities is None:
        return
    allowed = bool(getattr(capabilities, flag))
    if not allowed:
        logger.warning("mode_violation_blocked", extra={"action": action, "capability": flag})
        raise ModeViolation(f"{action} is not permitted in the current operating mode")
