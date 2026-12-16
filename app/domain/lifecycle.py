"""Meeting-instance lifecycle state machine (SHARED CONTRACT — owned by lead orchestrator).

All state changes MUST go through ``assert_transition`` (enforced by the meetings service,
persisted with optimistic concurrency via ``meeting_instances.version``).
"""

from __future__ import annotations

from app.core.exceptions import InvalidStateTransition
from app.domain.enums import MeetingState as S

TERMINAL_STATES: frozenset[S] = frozenset({S.COMPLETED, S.CANCELLED, S.SKIPPED})

# FAILED is not terminal: an operator (or reconciliation) may retry from FAILED.
ALLOWED_TRANSITIONS: dict[S, frozenset[S]] = {
    S.DISCOVERED: frozenset({S.INVITED, S.SKIPPED, S.CANCELLED, S.FAILED}),
    S.INVITED: frozenset({S.ACCEPTED, S.SCHEDULED, S.SKIPPED, S.CANCELLED, S.FAILED}),
    S.ACCEPTED: frozenset({S.SCHEDULED, S.SKIPPED, S.CANCELLED, S.FAILED}),
    # SCHEDULED -> SCHEDULED is a reschedule (times updated, no state change semantics)
    S.SCHEDULED: frozenset(
        {S.SCHEDULED, S.IN_PROGRESS, S.AWAITING_TRANSCRIPT, S.TRANSCRIPT_READY,
         S.SKIPPED, S.CANCELLED, S.FAILED}
    ),
    S.IN_PROGRESS: frozenset({S.AWAITING_TRANSCRIPT, S.TRANSCRIPT_READY, S.FAILED, S.CANCELLED}),
    S.AWAITING_TRANSCRIPT: frozenset({S.TRANSCRIPT_READY, S.SKIPPED, S.FAILED}),
    S.TRANSCRIPT_READY: frozenset({S.PROCESSING, S.SKIPPED, S.FAILED}),
    S.PROCESSING: frozenset({S.PENDING_REVIEW, S.DISTRIBUTING, S.SKIPPED, S.FAILED}),
    S.PENDING_REVIEW: frozenset({S.DISTRIBUTING, S.SKIPPED, S.PROCESSING, S.FAILED}),
    S.DISTRIBUTING: frozenset({S.COMPLETED, S.FAILED}),
    S.FAILED: frozenset(
        {S.AWAITING_TRANSCRIPT, S.TRANSCRIPT_READY, S.PROCESSING, S.DISTRIBUTING,
         S.SKIPPED, S.CANCELLED}
    ),
    S.CANCELLED: frozenset({S.INVITED, S.SCHEDULED}),  # event restored by organizer
    S.COMPLETED: frozenset(),
    S.SKIPPED: frozenset({S.INVITED, S.SCHEDULED}),  # e.g. organizer later added to allowlist
}

# States in which a calendar update (reschedule/cancel) still affects processing.
PRE_MEETING_STATES: frozenset[S] = frozenset(
    {S.DISCOVERED, S.INVITED, S.ACCEPTED, S.SCHEDULED}
)


def can_transition(current: S, target: S) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def assert_transition(current: S, target: S) -> None:
    if not can_transition(current, target):
        raise InvalidStateTransition(f"Illegal meeting transition {current} -> {target}")
