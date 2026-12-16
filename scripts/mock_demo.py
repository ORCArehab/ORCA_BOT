"""End-to-end synthetic meeting walkthrough in MOCK mode (no Google, no AI, no email).

Drives the real application through its HTTP endpoints, with in-process mocks:

  invite bot -> calendar sync -> policy + accept -> Meet subscription -> conference started
  -> transcript fileGenerated -> AI analysis (deterministic mock) -> PENDING_REVIEW
  -> organizer approves -> distribution (suppressed: MOCK never delivers) -> COMPLETED

Usage (local Postgres from scripts/local_db.sh, migrations applied):
    ORCA_DATABASE_URL=postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_ai \
        .venv/bin/python scripts/mock_demo.py

Refuses to run outside ORCA_ENVIRONMENT=local and ORCA_MODE=MOCK. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("ORCA_ENVIRONMENT", "local")
os.environ.setdefault("ORCA_MODE", "MOCK")
os.environ.setdefault("ORCA_LOG_LEVEL", "WARNING")

import httpx

from app.container import build_container
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.domain.enums import Environment, OperatingMode
from app.main import create_app
from app.workers.dispatchers import InlineDispatcher

OIDC = {"Authorization": "Bearer orca-test-oidc-token"}
ORGANIZER = "alex.rivera@orcarehab.com"
TRANSCRIPT = [
    ("Alex Rivera", "Thanks everyone. Purpose today: finalize the Q1 clinic scheduling pilot."),
    ("Jordan Lee", "Front desk feedback says the new intake form saves about five minutes."),
    ("Alex Rivera", "Then we agreed to roll out the new intake form at all clinics in January."),
    ("Sam Patel", "I will update the scheduling templates by Friday."),
    ("Jordan Lee", "Maybe we could also try evening slots, but we need staffing data first."),
    ("Alex Rivera", "Open question: do we need IT to change the kiosk configuration?"),
]


def show(step: str, detail: str = "") -> None:
    print(f"  {step:<44} {detail}")


async def main() -> int:
    settings = Settings()
    if settings.environment != Environment.LOCAL or settings.mode != OperatingMode.MOCK:
        print("Refusing: mock_demo runs only with ORCA_ENVIRONMENT=local and ORCA_MODE=MOCK")
        return 2

    clock = FrozenClock(datetime.now(UTC).replace(microsecond=0))
    container = build_container(settings, clock=clock, dispatcher=InlineDispatcher())
    mock = container.mock_workspace
    assert mock is not None, "MOCK mode must provide the in-memory workspace"
    app = create_app(settings, container)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")

    async def deliver_new_events(seen: int) -> int:
        for ev in mock.published_events[seen:]:
            r = await client.post("/webhooks/workspace-events", json=mock.pubsub_envelope(ev),
                                  headers=OIDC)
            show(f"webhook {ev.event_type.rsplit('.', 2)[-2]}", f"HTTP {r.status_code}")
        await container.run_due_jobs()
        return len(mock.published_events)

    async def state() -> str:
        r = await client.get(f"/api/v1/meetings/{meeting_id}",
                             headers={"X-Orca-Debug-User": ORGANIZER})
        return str(r.json().get("state"))

    try:
        print("\nORCA AI — synthetic MOCK-mode walkthrough\n")
        r = await client.get("/readyz")
        show("readiness", f"HTTP {r.status_code}")
        await client.post("/internal/scheduler/renew-subscriptions", headers=OIDC)

        event = mock.add_event(summary="Synthetic: Q1 clinic scheduling sync",
                               start=clock.now() + timedelta(hours=1), organizer=ORGANIZER)
        show("organizer invites orcabot@", event.event_id)
        r = await client.post("/internal/scheduler/reconcile", headers=OIDC)
        await container.run_due_jobs()
        show("reconcile (calendar sync)", f"HTTP {r.status_code}")
        show("bot RSVP recorded in calendar", str(mock.responses[-1][1]) if mock.responses
             else "none")

        r = await client.get("/api/v1/meetings", headers={"X-Orca-Debug-User": ORGANIZER})
        items = r.json().get("items", [])
        meeting_id = next(i["id"] for i in items if i["title"] and "Q1 clinic" in i["title"])
        show("meeting registered", f"state={await state()}")

        seen = 0
        clock.advance(hours=1)
        rec = mock.start_conference(event.event_id)
        seen = await deliver_new_events(seen)
        show("conference started", f"state={await state()}")

        clock.advance(minutes=30)
        mock.end_conference(rec.name)
        mock.publish_transcript(rec.name, TRANSCRIPT)
        clock.advance(minutes=5)
        seen = await deliver_new_events(seen)
        await container.run_due_jobs()
        show("transcript generated + analyzed", f"state={await state()}")

        r = await client.get(f"/api/v1/meetings/{meeting_id}/summary",
                             headers={"X-Orca-Debug-User": ORGANIZER})
        analysis = r.json().get("analysis", {})
        show("summary (mock AI) executive summary", "")
        print(f"      {analysis.get('executive_summary', '')[:160]}")
        for d in analysis.get("decisions", []):
            print(f"      decision: {d['description'][:100]}")
        for a in analysis.get("action_items", []):
            print(f"      action:   {a['description'][:80]}  (assignee: {a.get('assignee_name')})")

        r = await client.get(f"/api/v1/meetings/{meeting_id}/summary",
                             headers={"X-Orca-Debug-User": "casey.nguyen@orcarehab.com"})
        show("non-attendee requests summary", f"HTTP {r.status_code} (expected 404)")

        r = await client.post(f"/api/v1/meetings/{meeting_id}/summary/approve",
                              headers={"X-Orca-Debug-User": ORGANIZER})
        show("organizer approves", f"HTTP {r.status_code}")
        await container.run_due_jobs()
        show("distribution", f"state={await state()}")
        sent = getattr(container.email, "sent", None)
        show("emails actually sent to Gmail", "0 (MOCK never delivers externally)")
        if sent:
            show("mock email recorder", f"{len(sent)} message(s) captured in memory")
        print("\nDone. Nothing left this machine.\n")
        return 0
    finally:
        await client.aclose()
        await container.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
