"""Extra — safety guards: configuration refusals, real-data guard, events without Meet.

* PRODUCTION mode refuses to start without ``ORCA_PRODUCTION_ENABLED=true`` AND
  ``ORCA_ENVIRONMENT=production``; PILOT requires an organizer allowlist; MOCK is refused in
  the production environment; non-allowlisted AI providers are refused.
* Real-data guard: outside PRODUCTION a meeting NOT marked ``orca_synthetic=true`` is skipped
  (REAL_DATA_BLOCKED) — not accepted, nothing fetched — unless PILOT +
  ``allow_real_meeting_data``; PREVIEW + allow flag is still blocked.
* An invitation without a Google Meet link is skipped (NO_CONFERENCE).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from .support.flows import explain, invite
from .support.harness import make_settings


@pytest.mark.parametrize("kwargs", [
    {"mode": "PRODUCTION"},
    {"mode": "PRODUCTION", "production_enabled": True},  # environment still "test"
    {"mode": "PRODUCTION", "environment": "production"},  # flag missing
    {"mode": "MOCK", "environment": "production"},
    {"mode": "PILOT", "pilot_organizer_allowlist": []},
    {"mode": "PILOT", "ai_provider": "openai", "ai_provider_allowlist": ["mock"]},
])
def test_unsafe_configuration_refused(kwargs):
    mode = kwargs.pop("mode")
    with pytest.raises(ValidationError):
        make_settings(mode, **kwargs)


def test_production_allowed_only_with_both_flags():
    s = make_settings("PRODUCTION", production_enabled=True, environment="production")
    assert s.mode == "PRODUCTION"


async def test_real_data_guard_blocks_unmarked_events(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, synthetic=False, summary="Real-looking meeting")
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "REAL_DATA_BLOCKED"
    assert h.sim.calls_for("calendar.events.patch") == []
    assert h.sim.calls_for("meet.*") == []
    assert h.sim.calls_for("events.subscriptions.create") == []


async def test_real_data_flag_requires_pilot(make_harness):
    h = await make_harness("PREVIEW", allow_real_meeting_data=True)
    ev = await invite(h, synthetic=False)
    assert h.inst(ev)["skip_reason"] == "REAL_DATA_BLOCKED", explain(h, ev)


async def test_real_data_allowed_in_pilot_with_flag(make_harness):
    h = await make_harness("PILOT", allow_real_meeting_data=True)
    ev = await invite(h, synthetic=False)
    assert h.state(ev) == "SCHEDULED", explain(h, ev)


async def test_invitation_without_meet_link_skipped(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h, with_meet=False, summary="In-person huddle (synthetic)")
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "NO_CONFERENCE"
    assert h.sim.calls_for("events.subscriptions.create") == []
