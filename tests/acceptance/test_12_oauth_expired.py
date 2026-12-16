"""Scenario 12 — the bot's OAuth credentials expire / are revoked.

Acceptance criteria:
* short-lived access tokens expiring is transparent (refreshed automatically);
* refresh token revoked (``invalid_grant``): no crash (webhook 2xx, worker drains, /healthz OK),
  the job fails NON-retryably (FAILED, not RETRY_SCHEDULED; no retry storm against the token
  endpoint), and an operator-visible alert is emitted (ERROR+ log with CREDENTIALS_EXPIRED);
  no secret material is logged;
* after an operator re-authorizes (new refresh token stored in Secret Manager), processing
  recovers for new work.
"""

from __future__ import annotations

import logging

from .support.doubles import SIM_CLIENT_SECRET, oauth_secret_json
from .support.flows import explain, invite

ROTATED = "1//sim-refresh-token-rotated"


async def test_access_token_expiry_is_transparent(make_harness):
    h = await make_harness("PILOT")
    await invite(h)
    token_calls = len(h.sim.calls_for("oauth.token"))
    h.clock.advance(hours=2)  # every issued access token is now expired
    ev2 = await invite(h, summary="Second sync (synthetic)")
    assert h.state(ev2) == "SCHEDULED", explain(h, ev2)
    assert len(h.sim.calls_for("oauth.token")) > token_calls, "token was not refreshed"


async def _revoke_and_trigger(h):
    h.sim.revoke_refresh_tokens()
    ev = await invite(h, summary="After revocation (synthetic)", sync=False)
    r = await h.calendar_push()
    return ev, r


async def test_revoked_refresh_token_fails_cleanly_and_alerts(make_harness):
    h = await make_harness("PILOT")
    await invite(h)  # establishes the watch channel while credentials are valid
    token_calls = len(h.sim.calls_for("oauth.token"))
    ev, r = await _revoke_and_trigger(h)
    assert r.status_code < 300, "webhook must not fail because Google auth is broken"
    await h.advance(minutes=30)
    await h.advance(hours=2)

    assert h.db.instance(ev.id) is None
    syncs = [j for j in h.db.jobs("CALENDAR_SYNC") if j["status"] != "SUCCEEDED"]
    assert syncs, "expected a failed calendar sync" + explain(h)
    assert all(j["status"] == "FAILED" for j in syncs), \
        f"credential failure must be non-retryable: {[j['status'] for j in syncs]}"
    assert any("CREDENTIALS_EXPIRED" in (j["last_error"] or "") for j in syncs)
    refreshes = len(h.sim.calls_for("oauth.token")) - token_calls
    assert refreshes <= 2 * len(syncs) + 2, f"token endpoint hammered ({refreshes} calls)"

    alerts = [rec for rec in h.logs.at_least(logging.ERROR)
              if "CREDENTIALS_EXPIRED" in h.logs.format(rec)
              or "credential" in h.logs.format(rec).lower()]
    assert alerts, "no ERROR-level alert for expired credentials"
    dump = h.logs.dump()
    assert "sim-refresh-token" not in dump and SIM_CLIENT_SECRET not in dump

    health = await h.client.get("/healthz")
    assert health.status_code == 200


async def test_recovers_after_reauthorization_without_restart(make_harness):
    h = await make_harness("PILOT")
    await invite(h)
    ev, _ = await _revoke_and_trigger(h)
    await h.advance(minutes=30)
    assert h.db.instance(ev.id) is None

    h.sim.authorize(ROTATED)
    await h.secrets.set_secret(h.settings.google_oauth_secret_name, oauth_secret_json(ROTATED))
    h.clock.advance(minutes=10)
    ev2 = await invite(h, summary="After re-auth (synthetic)")
    await h.advance(minutes=5)
    assert h.db.instance(ev2.id) is not None, "did not recover after re-authorization" + \
        explain(h, ev2)
    assert h.state(ev2) == "SCHEDULED"
    used = [t.get("refresh_token") for t in h.sim.token_requests]
    assert ROTATED in used


async def test_recovers_after_reauthorization_and_restart(make_harness):
    h = await make_harness("PILOT")
    await invite(h)
    ev, _ = await _revoke_and_trigger(h)
    await h.advance(minutes=30)
    h.sim.authorize(ROTATED)
    h.secrets.values[h.settings.google_oauth_secret_name] = oauth_secret_json(ROTATED)
    await h.restart()
    h.clock.advance(minutes=10)
    ev2 = await invite(h, summary="After re-auth + restart (synthetic)")
    assert h.db.instance(ev2.id) is not None, explain(h, ev2)
    assert h.state(ev2) == "SCHEDULED"
    # the event missed while credentials were broken is picked up again as well
    await h.sync_calendar()
    assert h.db.instance(ev.id) is not None, "event missed during the outage never synced"
