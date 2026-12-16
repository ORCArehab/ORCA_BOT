"""Reusable scenario steps and assertions (requirement-level, implementation-agnostic)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..simulator.workspace import SimEvent
from .harness import Harness
from .people import ATTENDEE_1, ATTENDEE_2, ORGANIZER

TERMINAL_OR_REVIEW = {"PENDING_REVIEW", "DISTRIBUTING", "COMPLETED"}


def standard_lines(tag: str = "STD") -> list[tuple[str, str]]:
    return [
        (ORGANIZER, f"Welcome everyone, this is the weekly operations sync CANARY-{tag}."),
        (ATTENDEE_1, "We decided to move the clinic schedule launch to Friday."),
        (ATTENDEE_1, "I will prepare the rollout checklist by Thursday."),
        (ATTENDEE_2, "I'll update the staffing plan for next week."),
        (ORGANIZER, "Thanks all, that's everything for today."),
    ]


async def invite(h: Harness, *, summary: str = "Weekly Ops Sync (synthetic)",
                 organizer: str = ORGANIZER, attendees: list[Any] | None = None,
                 start_in_minutes: int = 60, duration: int = 30, sync: bool = True,
                 **kw: Any) -> SimEvent:
    ev = h.sim.add_event(summary=summary, organizer=organizer,
                         attendees=attendees if attendees is not None else [ATTENDEE_1,
                                                                            ATTENDEE_2],
                         start=h.clock.now() + timedelta(minutes=start_in_minutes),
                         duration_minutes=duration, **kw)
    if sync:
        await h.sync_calendar()
    return ev


async def to_summary(h: Harness, ev: SimEvent, lines: list[tuple[str, str]] | None = None,
                     **kw: Any) -> tuple[Any, Any]:
    """Run the meeting and wait for analysis; returns (conference, transcript)."""
    conf, tr = await h.run_meeting(ev, lines or standard_lines(), **kw)
    # allow any follow-up polling to complete
    await h.advance(minutes=1)
    return conf, tr


async def approve_and_deliver(h: Harness, ev: SimEvent, **kw: Any) -> Any:
    inst = h.inst(ev)
    r = await h.approve(inst["id"], **kw)
    assert r.status_code in (200, 202, 204), f"approve failed: {r.status_code} {r.text}"
    await h.reconcile()
    return r


async def full_run(h: Harness, ev: SimEvent, lines: list[tuple[str, str]] | None = None
                   ) -> None:
    await to_summary(h, ev, lines)
    st = h.state(ev)
    if st == "PENDING_REVIEW":
        await approve_and_deliver(h, ev)


async def advance_until(h: Harness, predicate: Any, *, step: dict[str, float],
                        max_steps: int = 30) -> bool:
    for _ in range(max_steps):
        if predicate():
            return True
        await h.advance(**step)
    return bool(predicate())


def latest_summary(h: Harness, ev: SimEvent) -> dict[str, Any] | None:
    rows = h.db.summaries(h.inst(ev)["id"])
    return rows[-1] if rows else None


def summary_text(row: dict[str, Any]) -> str:
    import json

    return json.dumps(row["analysis"], ensure_ascii=False)


def explain(h: Harness, ev: SimEvent | None = None) -> str:
    """Diagnostic dump appended to assertion messages (no secrets: synthetic data only)."""
    lines = []
    if ev is not None:
        row = h.db.instance(ev.id)
        if row:
            lines.append(f"instance state={row['state']} skip={row['skip_reason']} "
                         f"reason={row['state_reason']} conf={row['conference_record_name']}")
    for j in h.db.jobs():
        extra = "" if j["status"] == "SUCCEEDED" else f" run_after={j['run_after']}"
        lines.append(f"job {j['job_type']} {j['status']} attempts={j['attempts']} "
                     f"key={j['idempotency_key'][:60]} err={(j['last_error'] or '')[:160]}"
                     f"{extra}")
    lines.append(f"clock={h.clock.now()}")
    for d in h.db.deliveries():
        lines.append(f"delivery {d['kind']} {d['channel']} {d['recipient']} {d['status']} "
                     f"attempts={d['attempts']} err={(d['last_error'] or '')[:100]}")
    for c in h.sim.calls[-25:]:
        lines.append(f"google {c.op} {c.method} -> {c.status}")
    errs = [r for r in h.logs.records if r.levelname in ("ERROR", "CRITICAL", "WARNING")]
    for r in errs[-10:]:
        try:
            m = r.getMessage()
        except Exception:
            m = str(r.msg)
        lines.append(f"log {r.levelname} {r.name}: {m[:200]}")
    for resp in h.responses[-5:]:
        lines.append(f"http {resp.request.method} {resp.request.url.path} -> {resp.status_code}"
                     f" {resp.text[:160]}")
    return "\n  " + "\n  ".join(lines)
