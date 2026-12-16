"""Extra — inbound request verification with the REAL verifier (no test double).

A locally generated RSA key is published on the simulated Google certs endpoint
(``/oauth2/v1/certs`` PEM + ``/oauth2/v3/certs`` JWK); tokens are minted like Pub/Sub push /
Cloud Tasks OIDC tokens. Acceptance criteria:
* valid token from the configured push service account + audience -> accepted;
* missing / forged / expired / wrong-audience / wrong-service-account / unverified-email
  tokens -> 401/403, nothing enqueued, WEBHOOK_REJECTED audited;
* Calendar push with a wrong channel token is rejected and enqueues nothing;
* /internal endpoints refuse unauthenticated callers.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from .simulator.oidc import OidcSigner
from .simulator.push import workspace_event_envelope
from .support.flows import invite
from .support.harness import BASE_URL, PUBSUB_SA, TASKS_SA


@pytest.fixture
async def real(make_harness):
    """Production ``GoogleRequestVerifier`` (environment=test would otherwise select the
    StaticTestVerifier), fetching certs from the simulated Google endpoint over httpx."""
    from app.core.clock import FrozenClock

    from .support.doubles import SimSecretProvider
    from .support.harness import clock_start, make_settings, require

    verification = require("app.security.verification")
    settings = make_settings("PILOT")
    clock = FrozenClock(clock_start())
    verifier = verification.GoogleRequestVerifier(
        settings, secrets=SimSecretProvider(settings), clock=clock,
        http=httpx.AsyncClient(timeout=10))
    h = await make_harness("PILOT", verifier=verifier, clock=clock)
    signer = OidcSigner()
    signer.install(h.sim)
    h.oidc_signer = signer
    return h, signer


def _env():
    return workspace_event_envelope(
        event_type="google.workspace.meet.conference.v2.started",
        subject="//meet.googleapis.com/spaces/simunknown",
        data={"conferenceRecord": {"name": "conferenceRecords/simnope"}})


async def _post(h, token):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return await h.client.post("/webhooks/workspace-events", json=_env(), headers=headers)


async def test_valid_pubsub_token_accepted(real):
    h, signer = real
    tok = signer.mint(audience=BASE_URL, email=PUBSUB_SA, issued_at=h.clock.now())
    r = await _post(h, tok)
    assert r.status_code < 300, r.text
    assert len(h.db.jobs("HANDLE_MEET_EVENT")) <= 1


@pytest.mark.parametrize("case", ["missing", "garbage", "forged", "expired", "audience",
                                  "service_account", "unverified", "issuer"])
async def test_invalid_pubsub_tokens_rejected(real, case):
    h, signer = real
    now = h.clock.now()
    tok = {
        "missing": None,
        "garbage": "not-a-jwt",
        "forged": OidcSigner(kid=signer.kid).mint(audience=BASE_URL, email=PUBSUB_SA,
                                                  issued_at=now),
        "expired": signer.mint(audience=BASE_URL, email=PUBSUB_SA,
                               issued_at=now - timedelta(hours=3), lifetime=3600),
        "audience": signer.mint(audience="https://evil.example.com", email=PUBSUB_SA,
                                issued_at=now),
        "service_account": signer.mint(audience=BASE_URL,
                                       email="attacker@evil-project.iam.gserviceaccount.com",
                                       issued_at=now),
        "unverified": signer.mint(audience=BASE_URL, email=PUBSUB_SA, issued_at=now,
                                  email_verified=False),
        "issuer": signer.mint(audience=BASE_URL, email=PUBSUB_SA, issued_at=now,
                              issuer="https://evil.example.com"),
    }[case]
    r = await _post(h, tok)
    assert r.status_code in (401, 403), f"{case}: {r.status_code} {r.text}"
    assert h.db.jobs("HANDLE_MEET_EVENT") == []
    assert h.db.audit("WEBHOOK_REJECTED"), "rejected webhook not audited"


async def test_internal_endpoints_require_oidc(real):
    h, signer = real
    r = await h.client.post("/internal/scheduler/reconcile", json={})
    assert r.status_code in (401, 403)
    r = await h.client.post("/internal/tasks/run-job", json={"job_id": "00000000-0000-0000-0000"
                                                                       "-000000000000"})
    assert r.status_code in (401, 403)
    wrong = signer.mint(audience=BASE_URL, email=PUBSUB_SA, issued_at=h.clock.now())
    r = await h.client.post("/internal/tasks/run-job",
                            json={"job_id": "00000000-0000-0000-0000-000000000000"},
                            headers={"Authorization": f"Bearer {wrong}"})
    assert r.status_code in (401, 403), "Pub/Sub identity must not be able to run tasks"
    ok = signer.mint(audience=BASE_URL, email=TASKS_SA, issued_at=h.clock.now())
    r = await h.client.post("/internal/tasks/run-job",
                            json={"job_id": "00000000-0000-0000-0000-000000000000"},
                            headers={"Authorization": f"Bearer {ok}"})
    assert r.status_code in (200, 202, 404), r.text


async def test_calendar_push_with_wrong_channel_token_rejected(make_harness):
    h = await make_harness("PILOT")  # channel-token check is part of the verifier double too
    await invite(h)
    before = len(h.db.jobs("CALENDAR_SYNC"))
    r = await h.calendar_push(token="wrong-token", drain=False)
    assert r.status_code in (401, 403)
    assert len(h.db.jobs("CALENDAR_SYNC")) == before
    r = await h.calendar_push(omit_token=True, drain=False)
    assert r.status_code in (401, 403)
    assert len(h.db.jobs("CALENDAR_SYNC")) == before


async def test_calendar_push_with_real_verifier(real):
    h, _ = real
    ch = await h.ensure_watch()
    assert ch is not None
    before = len(h.db.jobs("CALENDAR_SYNC"))
    r = await h.calendar_push(channel=ch, token="forged-token", drain=False)
    assert r.status_code in (401, 403)
    assert len(h.db.jobs("CALENDAR_SYNC")) == before
    r = await h.calendar_push(channel=ch, drain=False)
    assert r.status_code < 300, r.text
    assert len(h.db.jobs("CALENDAR_SYNC")) == before + 1
