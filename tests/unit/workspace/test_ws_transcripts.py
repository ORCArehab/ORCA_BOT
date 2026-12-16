"""Transcript association rules — especially: never return another instance's transcript."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.clock import FrozenClock
from app.core.exceptions import (
    TranscriptAccessDenied,
    TranscriptNotReady,
    TranscriptUnavailable,
)
from app.database.models import MeetingInstance
from app.domain.enums import TranscriptSourceKind
from app.domain.models import CalendarEvent, ConferenceRecord, TranscriptRef
from app.integrations.mock_workspace import MockWorkspace
from app.integrations.transcripts import (
    DefaultTranscriptService,
    select_conference_record,
    select_transcript,
)

T0 = datetime(2026, 12, 1, 17, 0, tzinfo=UTC)  # first weekly occurrence


def instance_for(ev: CalendarEvent, ws: MockWorkspace, *, bind: str | None = None,
                 resolved_space: bool = True) -> MeetingInstance:
    space = ws.space_for_code(ev.meeting_code) if ev.meeting_code and resolved_space else None
    return MeetingInstance(
        id=uuid.uuid4(), meeting_id=uuid.uuid4(), calendar_event_id=ev.event_id,
        start_time=ev.start, end_time=ev.end, meeting_code=ev.meeting_code,
        meet_space_name=space, conference_record_name=bind, title=ev.summary,
    )


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0 + timedelta(days=30))


@pytest.fixture
def ws(clock: FrozenClock) -> MockWorkspace:
    return MockWorkspace(clock=clock)


@pytest.fixture
def svc(ws: MockWorkspace, clock: FrozenClock) -> DefaultTranscriptService:
    return DefaultTranscriptService(calendar=ws, meet=ws, docs=ws, clock=clock)


# ------------------------------------------------------------------ pure rules
def _rec(name: str, start: datetime, space: str = "spaces/S") -> ConferenceRecord:
    return ConferenceRecord(name=name, space_name=space, start_time=start)


def test_select_record_window_and_closest() -> None:
    start, end = T0, T0 + timedelta(minutes=30)
    kw = {"space_name": "spaces/S", "start": start, "end": end,
          "before": timedelta(minutes=30), "after": timedelta(minutes=60)}
    recs = [_rec("conferenceRecords/early", start - timedelta(minutes=31)),  # outside
            _rec("conferenceRecords/a", start + timedelta(minutes=10)),
            _rec("conferenceRecords/b", start - timedelta(minutes=4)),  # closest
            _rec("conferenceRecords/late", end + timedelta(minutes=61)),  # outside
            _rec("conferenceRecords/other", start, space="spaces/OTHER")]  # wrong space
    assert select_conference_record(recs, **kw) == recs[2]  # type: ignore[arg-type]
    edge = [_rec("conferenceRecords/edge", end + timedelta(minutes=60))]
    assert select_conference_record(edge, **kw) == edge[0]  # type: ignore[arg-type]
    assert select_conference_record(recs[:1] + recs[3:4], **kw) is None  # type: ignore[arg-type]


def test_select_transcript_prefers_file_generated() -> None:
    def ref(name: str, state: str, minute: int) -> TranscriptRef:
        return TranscriptRef(source=TranscriptSourceKind.MEET_API, transcript_name=name,
                             state=state, start_time=T0 + timedelta(minutes=minute),
                             end_time=T0 + timedelta(minutes=minute + 30))
    assert select_transcript([ref("s", "STARTED", 0)]) is None
    ended = [ref("e", "ENDED", 0)]
    assert select_transcript(ended) is None  # ENDED is not ready (file not generated)
    grace = timedelta(hours=3)
    assert select_transcript(ended, now=T0 + timedelta(hours=1), ended_grace=grace) is None
    assert select_transcript(ended, now=T0 + timedelta(hours=4), ended_grace=grace
                             ) == ended[0]  # safety net if the file never gets generated
    assert select_transcript([ref("e", "ENDED", 0), ref("f", "FILE_GENERATED", 9)]
                             ).transcript_name == "f"  # type: ignore[union-attr]
    assert select_transcript([ref("f2", "FILE_GENERATED", 9), ref("f1", "FILE_GENERATED", 1)]
                             ).transcript_name == "f1"  # type: ignore[union-attr]


# ------------------------------------------------------------------ recurring isolation
async def test_recurring_meeting_never_cross_associates(ws: MockWorkspace,
                                                        svc: DefaultTranscriptService) -> None:
    occ = ws.add_recurring_event(first_start=T0, count=3, summary="Synthetic weekly sync")
    spaces = {ws.space_for_code(e.meeting_code or "") for e in occ}
    assert len(spaces) == 1  # one Meet space reused by every occurrence

    # Week 1 and week 3 happen with transcripts; week 2 is skipped entirely.
    rec1 = ws.start_conference(occ[0].event_id, start_time=occ[0].start)
    ws.end_conference(rec1.name, end_time=T0 + timedelta(minutes=29))
    tr1 = ws.publish_transcript(rec1.name, [("Alex Rivera", "week one")])
    assert occ[2].start is not None
    rec3 = ws.start_conference(occ[2].event_id, start_time=occ[2].start + timedelta(minutes=3))
    tr3 = ws.publish_transcript(rec3.name, [("Alex Rivera", "week three")])

    r1 = await svc.find_transcript(instance_for(occ[0], ws))
    r2 = await svc.find_transcript(instance_for(occ[1], ws))
    r3 = await svc.find_transcript(instance_for(occ[2], ws))
    assert r1 is not None
    assert r1.transcript_name == tr1.transcript_name
    assert r1.conference_record_name == rec1.name
    assert r2 is None  # nothing in week 2's window -> never week 1's or week 3's transcript
    assert r3 is not None
    assert r3.transcript_name == tr3.transcript_name
    t3 = await svc.fetch(r3)
    assert [s.text for s in t3.segments] == ["week three"]


async def test_ad_hoc_reuse_of_meet_link_outside_window_ignored(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    # Someone reuses the same Meet link 3 hours later (outside start-30m .. end+60m).
    rec = ws.start_conference(ev.event_id, start_time=T0 + timedelta(hours=3))
    ws.publish_transcript(rec.name, [("Jamie Chen", "unrelated meeting")])
    assert await svc.find_transcript(instance_for(ev, ws)) is None


async def test_bound_record_is_used_exactly(ws: MockWorkspace,
                                            svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    a = ws.start_conference(ev.event_id, start_time=T0)
    b = ws.start_conference(ev.event_id, start_time=T0 + timedelta(minutes=5))
    ws.publish_transcript(a.name, [("A", "first")])
    tb = ws.publish_transcript(b.name, [("B", "second")])
    ref = await svc.find_transcript(instance_for(ev, ws, bind=b.name))
    assert ref is not None
    assert ref.transcript_name == tb.transcript_name
    # unbound -> closest start (a) wins
    ref2 = await svc.find_transcript(instance_for(ev, ws))
    assert ref2 is not None
    assert ref2.conference_record_name == a.name


async def test_bound_record_in_other_space_rejected(ws: MockWorkspace,
                                                    svc: DefaultTranscriptService) -> None:
    ev1 = ws.add_event(start=T0)
    ev2 = ws.add_event(start=T0)
    other = ws.start_conference(ev2.event_id, start_time=T0)
    ws.publish_transcript(other.name, [("X", "other")])
    assert await svc.find_transcript(instance_for(ev1, ws, bind=other.name)) is None


async def test_space_resolved_from_meeting_code(ws: MockWorkspace,
                                                svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    ws.publish_transcript(rec.name, [("A", "hi")])
    ref = await svc.find_transcript(instance_for(ev, ws, resolved_space=False))
    assert ref is not None
    assert "meet.resolve_space" in ws.calls


async def test_transcript_still_started_returns_none(ws: MockWorkspace,
                                                     svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    ws.publish_transcript(rec.name, [("A", "partial")], state="STARTED")
    assert await svc.find_transcript(instance_for(ev, ws)) is None


async def test_no_meet_link_returns_none(ws: MockWorkspace,
                                         svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0, with_meet=False)
    assert await svc.find_transcript(instance_for(ev, ws)) is None


# ------------------------------------------------------------------ fallback + denial
async def test_meet_denied_falls_back_to_calendar_attachment(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    occ = ws.add_recurring_event(first_start=T0, count=2)
    rec0 = ws.start_conference(occ[0].event_id, start_time=T0)
    ws.publish_transcript(rec0.name, [("Alex Rivera", "week one doc")],
                          attach_to_event=occ[0].event_id)
    ws.deny_access("meet")
    ref = await svc.find_transcript(instance_for(occ[0], ws))
    assert ref is not None
    assert ref.source == TranscriptSourceKind.DOCS_ATTACHMENT
    t = await svc.fetch(ref)
    assert t.segments[0].text == "week one doc"
    # The second occurrence must NOT pick up week one's attachment (Meet denied, past grace).
    with pytest.raises(TranscriptAccessDenied):
        await svc.find_transcript(instance_for(occ[1], ws))


async def test_meet_denied_within_grace_returns_none(ws: MockWorkspace,
                                                     clock: FrozenClock) -> None:
    svc = DefaultTranscriptService(calendar=ws, meet=ws, docs=ws, clock=clock)
    ev = ws.add_event(start=clock.now() - timedelta(minutes=40))
    ws.deny_access("meet")
    assert await svc.find_transcript(instance_for(ev, ws)) is None  # attachment may appear


async def test_meet_and_calendar_denied_raises(ws: MockWorkspace,
                                               svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0 + timedelta(days=30))
    ws.deny_access("meet", "calendar")
    with pytest.raises(TranscriptAccessDenied):
        await svc.find_transcript(instance_for(ev, ws))


async def test_fetch_meet_denied_uses_doc_then_denied(ws: MockWorkspace,
                                                      svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    ws.publish_transcript(rec.name, [("A", "via doc")])
    ref = await svc.find_transcript(instance_for(ev, ws))
    assert ref is not None
    ws.deny_access("meet")
    assert (await svc.fetch(ref)).segments[0].text == "via doc"
    ws.deny_access("docs")
    with pytest.raises(TranscriptAccessDenied):
        await svc.fetch(ref)


async def test_fetch_entries_expired_falls_back_or_unavailable(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    ref = ws.publish_transcript(rec.name, [("A", "old")])
    assert ref.transcript_name is not None
    del ws.entries[ref.transcript_name]  # Google deletes entries after 30 days
    assert (await svc.fetch(ref)).segments[0].text == "old"
    del ws.documents[ref.docs_document_id or ""]
    with pytest.raises(TranscriptUnavailable):
        await svc.fetch(ref)


async def test_fetch_empty_entries(ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    ref = ws.publish_transcript(rec.name, [], state="ENDED")
    with pytest.raises(TranscriptNotReady):
        await svc.fetch(ref)
    no_doc = ref.model_copy(update={"state": "FILE_GENERATED", "docs_document_id": None})
    with pytest.raises(TranscriptUnavailable):
        await svc.fetch(no_doc)


async def test_attachment_title_must_look_like_transcript(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    from app.domain.models import EventAttachment
    from app.integrations.transcripts import DOCS_MIME

    ev = ws.add_event(start=T0)
    ws.update_event(ev.event_id, attachments=(
        EventAttachment(file_id="agenda1", title="Agenda", mime_type=DOCS_MIME),
        EventAttachment(file_id="pdf1", title="Transcript.pdf", mime_type="application/pdf")))
    ws.deny_access("meet")
    with pytest.raises(TranscriptAccessDenied):
        await svc.find_transcript(instance_for(ev, ws))


# ------------------------------------------------------------------ F9: fetch-time Docs fallback
def _event_ref(ref: TranscriptRef) -> TranscriptRef:
    """A ref as built from a transcript.fileGenerated event: Meet names only, no Doc id."""
    return TranscriptRef(source=TranscriptSourceKind.MEET_API,
                         conference_record_name=ref.conference_record_name,
                         transcript_name=ref.transcript_name, state="FILE_GENERATED")


async def test_fetch_meet_403_falls_back_to_instance_attachment(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("Alex Rivera", "from the doc")],
                                      attach_to_event=ev.event_id)
    ws.deny_access("meet")
    t = await svc.fetch(_event_ref(published), instance=instance_for(ev, ws))
    assert t.ref.source == TranscriptSourceKind.DOCS_ATTACHMENT
    assert t.ref.docs_document_id == published.docs_document_id
    assert t.ref.transcript_name == published.transcript_name  # provenance kept
    assert [s.text for s in t.segments] == ["from the doc"]
    assert "calendar.get_event" in ws.calls


async def test_fetch_meet_403_without_instance_is_denied(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("A", "x")], attach_to_event=ev.event_id)
    ws.deny_access("meet")
    with pytest.raises(TranscriptAccessDenied):
        await svc.fetch(_event_ref(published))


async def test_fetch_fallback_never_uses_another_instances_attachment(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    occ = ws.add_recurring_event(first_start=T0, count=2)
    rec0 = ws.start_conference(occ[0].event_id, start_time=T0)
    week1 = ws.publish_transcript(rec0.name, [("A", "week one")],
                                  attach_to_event=occ[0].event_id)
    assert occ[1].start is not None
    rec1 = ws.start_conference(occ[1].event_id, start_time=occ[1].start)
    week2 = ws.publish_transcript(rec1.name, [("A", "week two")])  # no attachment on week 2
    ws.deny_access("meet")
    with pytest.raises(TranscriptAccessDenied):
        await svc.fetch(_event_ref(week2), instance=instance_for(occ[1], ws))
    t1 = await svc.fetch(_event_ref(week1), instance=instance_for(occ[0], ws))
    assert t1.segments[0].text == "week one"


async def test_fetch_meet_403_and_doc_403_is_denied(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("A", "x")], attach_to_event=ev.event_id)
    ws.deny_access("meet", "docs")
    with pytest.raises(TranscriptAccessDenied):
        await svc.fetch(_event_ref(published), instance=instance_for(ev, ws))


async def test_fetch_linked_doc_denied_then_attachment_used(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("A", "attached copy")],
                                      attach_to_event=ev.event_id)
    ws.deny_access("meet")
    ws.deny_access(resource="linked-doc-1")
    ws.documents["linked-doc-1"] = ()
    linked = _event_ref(published).model_copy(update={"docs_document_id": "linked-doc-1"})
    t = await svc.fetch(linked, instance=instance_for(ev, ws))
    assert t.ref.docs_document_id == published.docs_document_id
    assert t.segments[0].text == "attached copy"


async def test_fetch_entries_expired_uses_attachment(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("A", "kept in doc")],
                                      attach_to_event=ev.event_id)
    del ws.entries[published.transcript_name or ""]
    t = await svc.fetch(_event_ref(published), instance=instance_for(ev, ws))
    assert t.ref.source == TranscriptSourceKind.DOCS_ATTACHMENT


async def test_find_transcript_list_403_uses_attachment(
        ws: MockWorkspace, svc: DefaultTranscriptService) -> None:
    ev = ws.add_event(start=T0)
    rec = ws.start_conference(ev.event_id, start_time=T0)
    published = ws.publish_transcript(rec.name, [("A", "doc")], attach_to_event=ev.event_id)
    ws.deny_access(resource=rec.name)  # transcripts.list on this record -> 403
    ref = await svc.find_transcript(instance_for(ev, ws))
    assert ref is not None
    assert ref.source == TranscriptSourceKind.DOCS_ATTACHMENT
    assert ref.docs_document_id == published.docs_document_id
    assert ref.conference_record_name == rec.name
