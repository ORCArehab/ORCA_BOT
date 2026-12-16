"""Scenario 27 — transcript retention expires.

Acceptance criteria:
* REFERENCE_ONLY (default): transcript text is never stored (content NULL from the start);
* TEMPORARY: text stored with ``content_expires_at`` = now + transcript_retention_days;
  after expiry the retention sweep purges the text (content NULL, purged_at set) but KEEPS the
  Google reference (transcript_name / conference record); TRANSCRIPT_PURGED audited;
  the summary remains;
* summaries are deleted after summary_retention_days (DATA_DELETED audited), while audit
  events survive.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite, to_summary


async def _sweep(h):
    r = await h.internal("/internal/scheduler/retention")
    assert r.status_code < 300, r.text
    await h.drain()


async def test_reference_only_never_stores_text(make_harness):
    h = await make_harness("PILOT")
    ev = await invite(h)
    await to_summary(h, ev)
    refs = h.db.transcripts(h.inst(ev)["id"])
    assert refs and all(t["content"] is None for t in refs)
    assert "CANARY-STD" not in repr(refs)


async def test_temporary_transcript_purged_reference_kept(make_harness):
    h = await make_harness("PILOT", transcript_persistence="TEMPORARY",
                           transcript_retention_days=7)
    ev = await invite(h)
    _, tr = await to_summary(h, ev)
    inst = h.inst(ev)
    t = h.db.transcripts(inst["id"])[0]
    assert t["content"] and "CANARY-STD" in t["content"], "TEMPORARY should store text"
    assert t["content_expires_at"] is not None
    expected = h.clock.now() + timedelta(days=7)
    assert abs((t["content_expires_at"] - expected).total_seconds()) < 3 * 3600

    h.clock.advance(days=6)
    await _sweep(h)
    assert h.db.transcripts(inst["id"])[0]["content"] is not None, "purged too early"

    h.clock.advance(days=2)
    await _sweep(h)
    t = h.db.transcripts(inst["id"])[0]
    assert t["content"] is None, explain(h, ev)
    assert t["purged_at"] is not None
    assert t["transcript_name"] == tr.name, "reference must be kept after purge"
    assert h.db.audit("TRANSCRIPT_PURGED")
    assert h.db.summaries(inst["id"]), "summary must survive transcript purge"
    assert "CANARY-STD" not in repr(h.db.audit())


async def test_summary_retention_deletes_summary_keeps_audit(make_harness):
    h = await make_harness("PILOT", summary_retention_days=30)
    ev = await invite(h)
    await to_summary(h, ev)
    inst = h.inst(ev)
    assert h.db.summaries(inst["id"])
    audit_before = len(h.db.audit())
    h.clock.advance(days=31)
    await _sweep(h)
    assert h.db.summaries(inst["id"]) == [], "summary not deleted after retention"
    assert h.db.action_items(inst["id"]) == []
    assert h.db.audit("DATA_DELETED")
    assert len(h.db.audit()) >= audit_before


async def test_summary_retention_scrubs_meeting_metadata(make_harness):
    """M2: once the summary retention expires, meeting titles and participant lists are scrubbed
    too (data minimization), and a later calendar sync never re-processes the tombstone."""
    h = await make_harness("PILOT", summary_retention_days=30)
    ev = await invite(h, summary="Quarterly plan CANARY-TITLE (synthetic)")
    await to_summary(h, ev)
    inst = h.inst(ev)
    assert h.db.participants(inst["id"])
    h.clock.advance(days=31)
    await _sweep(h)
    row = h.db.instance_by_id(inst["id"])
    assert row is None or (row["title"] is None and row["deleted_at"] is not None), row
    assert h.db.participants(inst["id"]) == []
    assert "CANARY-TITLE" not in h.db.all_text(), "meeting title survived retention"
    calls_before = len(h.sim.calls_for("calendar.events.patch"))
    await h.sync_calendar()
    await h.drain()
    assert len(h.sim.calls_for("calendar.events.patch")) == calls_before
    assert h.ai.call_count == 1
