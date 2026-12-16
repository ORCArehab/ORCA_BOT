"""Operating-mode capability matrix (SHARED CONTRACT — owned by lead orchestrator).

Every side-effecting component must consult ``capabilities(settings)`` before acting.
Security regression tests (Agent 6) assert this table; do not loosen without review.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import OperatingMode as M


@dataclass(frozen=True, slots=True)
class Capabilities:
    use_real_google: bool  # any call to Google APIs
    modify_calendar: bool  # accept/decline invitations, create watch channels
    create_subscriptions: bool  # Workspace Events subscriptions
    retrieve_transcripts: bool
    run_ai: bool
    use_real_ai: bool  # call a non-mock provider
    external_delivery: bool  # send real Gmail / Chat messages
    require_approval: bool
    restrict_to_pilot_allowlist: bool
    # Bot joins meetings by phone and records/transcribes them (visible to participants;
    # still requires settings.phone_dialin_enabled).
    join_by_phone: bool


_MATRIX: dict[M, Capabilities] = {
    M.MOCK: Capabilities(
        use_real_google=False, modify_calendar=True, create_subscriptions=True,
        retrieve_transcripts=True, run_ai=True, use_real_ai=False, external_delivery=False,
        require_approval=False, restrict_to_pilot_allowlist=False, join_by_phone=True,
    ),
    M.READ_ONLY: Capabilities(
        use_real_google=True, modify_calendar=False, create_subscriptions=True,
        retrieve_transcripts=True, run_ai=False, use_real_ai=False, external_delivery=False,
        require_approval=True, restrict_to_pilot_allowlist=False, join_by_phone=False,
    ),
    M.PREVIEW: Capabilities(
        use_real_google=True, modify_calendar=False, create_subscriptions=True,
        retrieve_transcripts=True, run_ai=True, use_real_ai=True, external_delivery=False,
        require_approval=True, restrict_to_pilot_allowlist=False, join_by_phone=True,
    ),
    M.PILOT: Capabilities(
        use_real_google=True, modify_calendar=True, create_subscriptions=True,
        retrieve_transcripts=True, run_ai=True, use_real_ai=True, external_delivery=True,
        require_approval=True, restrict_to_pilot_allowlist=True, join_by_phone=True,
    ),
    M.PRODUCTION: Capabilities(
        use_real_google=True, modify_calendar=True, create_subscriptions=True,
        retrieve_transcripts=True, run_ai=True, use_real_ai=True, external_delivery=True,
        require_approval=False, restrict_to_pilot_allowlist=False, join_by_phone=True,
    ),
}


def capabilities_for(mode: M) -> Capabilities:
    return _MATRIX[mode]
