"""SummaryDistributionService: policy enforcement, dedupe, retries, mode gates."""

from __future__ import annotations

from datetime import timedelta

import pytest
from notif_fakes import (
    ATTENDEE,
    ATTENDEE2,
    DOCS_URL,
    EXTERNAL,
    ORGANIZER,
    SPACE_DEPT,
    SPACE_NOT_ALLOWLISTED,
    SPACE_OK,
    Builder,
    FakeAudit,
    FakePolicy,
    FakeStore,
    attendees,
    make_analysis,
    make_settings,
    seed_meeting,
)

from app.core.clock import FrozenClock
from app.core.exceptions import DeliveryError, NotFoundError, PermanentDeliveryError, PolicyDenied
from app.domain.enums import (
    AttendeeResponse,
    AuditAction,
    DeliveryChannel,
    DeliveryStatus,
    OperatingMode,
    Sensitivity,
    SummaryStatus,
)
from app.domain.models import ActionItem, CalendarAttendee
from app.notifications.mock import MockChatSender, MockEmailSender


def rows(store: FakeStore, channel: DeliveryChannel | None = None) -> list:  # type: ignore[type-arg]
    return [d for d in store.deliveries.values() if channel is None or d.channel == channel]


def denied_targets(audit: FakeAudit) -> dict[str, str]:
    return {r.target or "": r.details["reason"]
            for r in audit.actions(AuditAction.RECIPIENT_DENIED)}


# --------------------------------------------------------------------------------- status gate
@pytest.mark.parametrize("status", [SummaryStatus.DRAFT, SummaryStatus.REJECTED,
                                    SummaryStatus.PENDING_REVIEW])
async def test_unapproved_summary_never_distributed(build_distributor: Builder, store: FakeStore,
                                                    email: MockEmailSender,
                                                    status: SummaryStatus) -> None:
    _, sid = seed_meeting(store, status=status)
    with pytest.raises(PolicyDenied):
        await build_distributor().distribute(sid)
    assert email.sent == []
    assert rows(store) == []


async def test_pending_review_allowed_only_when_auto_approval(build_distributor: Builder,
                                                              store: FakeStore,
                                                              email: MockEmailSender) -> None:
    _, sid = seed_meeting(store, status=SummaryStatus.PENDING_REVIEW)
    assert await build_distributor(require_manual_approval=False).distribute(sid)
    assert len(email.sent) == 1
    _, sid2 = seed_meeting(store, status=SummaryStatus.DRAFT)
    with pytest.raises(PolicyDenied):
        await build_distributor(require_manual_approval=False).distribute(sid2)


async def test_unknown_summary(build_distributor: Builder) -> None:
    import uuid

    with pytest.raises(NotFoundError):
        await build_distributor().distribute(uuid.uuid4())


# ---------------------------------------------------------------------- recipient policy
async def test_organizer_only_by_default(build_distributor: Builder, store: FakeStore,
                                         email: MockEmailSender, chat: MockChatSender,
                                         policy: FakePolicy) -> None:
    _, sid = seed_meeting(store)
    assert await build_distributor(chat_space_allowlist=[]).distribute(sid)
    assert [m.to for m in email.sent] == [(ORGANIZER,)]
    # AI-provided assignee emails (ATTENDEE, EXTERNAL) are never candidates.
    candidates = [r.address for r in policy.calls[0]]
    assert candidates == [ORGANIZER]
    assert EXTERNAL not in candidates
    assert ATTENDEE not in candidates


async def test_ai_emails_never_become_recipients(build_distributor: Builder, store: FakeStore,
                                                 email: MockEmailSender,
                                                 policy: FakePolicy) -> None:
    analysis = make_analysis(action_items=(
        ActionItem(description="x", assignee_email="ceo@orcarehab.com"),
        ActionItem(description="y", assignee_email="attacker@example.com"),
    ))
    _, sid = seed_meeting(store, analysis=analysis)
    await build_distributor(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
                            chat_space_allowlist=[]).distribute(sid)
    sent_to = {a for m in email.sent for a in m.to}
    assert "ceo@orcarehab.com" not in sent_to
    assert "attacker@example.com" not in sent_to
    assert all("ceo@" not in r.address for c in policy.calls for r in c)


async def test_internal_attendees_policy_excludes_external_declined_bot(
        build_distributor: Builder, store: FakeStore, email: MockEmailSender) -> None:
    parts = attendees(
        CalendarAttendee(email=ATTENDEE2, response_status=AttendeeResponse.DECLINED),
        CalendarAttendee(email="room-1@orcarehab.com", resource=True),
    )
    _, sid = seed_meeting(store, participants=parts)
    assert await build_distributor(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES",
                                   chat_space_allowlist=[]).distribute(sid)
    assert sorted(a for m in email.sent for a in m.to) == sorted([ATTENDEE, ORGANIZER])


async def test_external_never_even_if_policy_allows(build_distributor: Builder, store: FakeStore,
                                                    email: MockEmailSender, audit: FakeAudit,
                                                    policy: FakePolicy) -> None:
    """Defence in depth: even a misbehaving policy cannot get an external address emailed."""
    async def allow_all(context, candidates):  # type: ignore[no-untyped-def]
        from app.domain.models import RecipientDecision
        return [RecipientDecision(recipient=c, allowed=True, reason="ok") for c in candidates]

    policy.authorize_recipients = allow_all  # type: ignore[method-assign]
    _, sid = seed_meeting(store)
    store_instance = next(iter(store.instances.values()))
    store_instance.organizer_email = EXTERNAL
    await build_distributor(chat_space_allowlist=[]).distribute(sid)
    assert email.sent == []
    assert denied_targets(audit) == {EXTERNAL: "external recipient"}


async def test_policy_denial_audited(build_distributor: Builder, store: FakeStore,
                                     email: MockEmailSender, audit: FakeAudit,
                                     policy: FakePolicy) -> None:
    policy.deny.add(ORGANIZER)
    _, sid = seed_meeting(store)
    assert await build_distributor(chat_space_allowlist=[]).distribute(sid)
    assert email.sent == []
    assert denied_targets(audit) == {ORGANIZER: "policy: forced"}


async def test_pilot_allowlist_is_policy_authority(build_distributor: Builder,
                                                  store: FakeStore, email: MockEmailSender,
                                                  audit: FakeAudit, policy: FakePolicy) -> None:
    """Lead decision F5: the distributor does not re-implement the PILOT allowlist; it obeys
    the policy's decisions (FakePolicy here allows; real-policy behaviour is covered in
    test_notif_with_real_policy.py)."""
    _, sid = seed_meeting(store)
    await build_distributor(mode=OperatingMode.PILOT, pilot_recipient_allowlist=[ATTENDEE],
                            chat_space_allowlist=[]).distribute(sid)
    assert [m.to for m in email.sent] == [(ORGANIZER,)]
    policy.deny.add(ORGANIZER)
    _, sid2 = seed_meeting(store)
    await build_distributor(mode=OperatingMode.PILOT, chat_space_allowlist=[]).distribute(sid2)
    assert len(email.sent) == 1
    assert denied_targets(audit) == {ORGANIZER: "policy: forced"}


# ---------------------------------------------------------------------------- chat spaces
async def test_chat_space_not_allowlisted_denied(build_distributor: Builder, store: FakeStore,
                                                 chat: MockChatSender, audit: FakeAudit,
                                                 policy: FakePolicy) -> None:
    chat.space_members[SPACE_NOT_ALLOWLISTED] = {ORGANIZER}
    policy.allowlisted_spaces = {SPACE_OK, SPACE_NOT_ALLOWLISTED}
    _, sid = seed_meeting(store)
    # settings allowlist (authoritative here) only has SPACE_OK
    await build_distributor(chat_space_allowlist=[SPACE_OK]).distribute(sid)
    assert [m.space for m in chat.posted] == [SPACE_OK]
    assert SPACE_NOT_ALLOWLISTED not in {r.address for c in policy.calls for r in c}

    policy.allowlisted_spaces = set()  # policy denies => audited
    _, sid2 = seed_meeting(store)
    await build_distributor(chat_space_allowlist=[SPACE_OK]).distribute(sid2)
    assert denied_targets(audit)[SPACE_OK] == "policy: space not allowlisted"


async def test_department_space_not_used_because_one_participant_is_in_it(
        build_distributor: Builder, store: FakeStore, chat: MockChatSender,
        audit: FakeAudit) -> None:
    _, sid = seed_meeting(store)
    assert await build_distributor().distribute(sid)
    assert [m.space for m in chat.posted] == [SPACE_OK]  # organizer-only space
    assert "not authorized" in denied_targets(audit)[SPACE_DEPT]


async def test_space_with_unauthorized_member_denied(build_distributor: Builder,
                                                     store: FakeStore, chat: MockChatSender,
                                                     audit: FakeAudit) -> None:
    chat.space_members[SPACE_OK] = {ORGANIZER, ATTENDEE}  # ATTENDEE not authorized (org-only)
    _, sid = seed_meeting(store)
    await build_distributor(chat_space_allowlist=[SPACE_OK]).distribute(sid)
    assert chat.posted == []
    assert "1 space member(s) not authorized" in denied_targets(audit)[SPACE_OK]
    # ...but allowed once the attendee is an authorized recipient
    _, sid2 = seed_meeting(store)
    await build_distributor(chat_space_allowlist=[SPACE_OK],
                            recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES").distribute(sid2)
    assert [m.space for m in chat.posted] == [SPACE_OK]


async def test_unverifiable_membership_denied(build_distributor: Builder, store: FakeStore,
                                              chat: MockChatSender, audit: FakeAudit) -> None:
    chat.unverifiable_spaces.add(SPACE_OK)
    _, sid = seed_meeting(store)
    assert await build_distributor(chat_space_allowlist=[SPACE_OK]).distribute(sid)
    assert chat.posted == []
    assert denied_targets(audit)[SPACE_OK].startswith("membership unverifiable")


async def test_transient_membership_error_defers(build_distributor: Builder, store: FakeStore,
                                                 chat: MockChatSender, audit: FakeAudit) -> None:
    async def flaky(space: str) -> frozenset[str]:
        raise DeliveryError("503")

    original = chat.list_member_emails
    chat.list_member_emails = flaky  # type: ignore[method-assign]
    _, sid = seed_meeting(store)
    svc = build_distributor(chat_space_allowlist=[SPACE_OK])
    assert await svc.distribute(sid) is False  # not complete: chat deferred
    assert SPACE_OK not in denied_targets(audit)
    chat.list_member_emails = original  # type: ignore[method-assign]
    assert await svc.distribute(sid) is True
    assert [m.space for m in chat.posted] == [SPACE_OK]


async def test_sensitive_meeting_never_posted_to_chat(build_distributor: Builder,
                                                      store: FakeStore, chat: MockChatSender,
                                                      email: MockEmailSender,
                                                      audit: FakeAudit) -> None:
    _, sid = seed_meeting(store, sensitivity=Sensitivity.HR)
    assert await build_distributor().distribute(sid)
    assert chat.posted == []
    assert len(email.sent) == 1
    assert "HR meeting" in denied_targets(audit)[SPACE_OK]


# ------------------------------------------------------------------------- idempotency
async def test_distribute_twice_sends_once(build_distributor: Builder, store: FakeStore,
                                           email: MockEmailSender, chat: MockChatSender,
                                           audit: FakeAudit) -> None:
    _, sid = seed_meeting(store)
    svc = build_distributor()
    assert await svc.distribute(sid)
    assert await svc.distribute(sid)
    assert len(email.sent) == 1
    assert len(chat.posted) == 1
    assert len(audit.actions(AuditAction.DELIVERY_SENT)) == 2  # one email + one chat
    assert {d.status for d in rows(store)} == {DeliveryStatus.SENT}
    assert email.sent[0].idempotency_key == rows(store, DeliveryChannel.EMAIL)[0].idempotency_key


async def test_concurrent_sending_row_not_resent(build_distributor: Builder, store: FakeStore,
                                                 email: MockEmailSender) -> None:
    _, sid = seed_meeting(store)
    svc = build_distributor(chat_space_allowlist=[])
    # Simulate another worker that claimed the row and died before mark_sent.
    async with svc._uow() as uow:
        inst = next(iter(store.instances))
        row = await uow.deliveries.get_or_create(sid, inst, DeliveryChannel.EMAIL, ORGANIZER)
        await uow.deliveries.claim_for_send(row.id)
    assert await svc.distribute(sid) is False
    assert email.sent == []


async def test_partial_failure_retries_only_failed_channel(build_distributor: Builder,
                                                           store: FakeStore,
                                                           email: MockEmailSender,
                                                           chat: MockChatSender,
                                                           clock: FrozenClock) -> None:
    _, sid = seed_meeting(store)
    chat.fail_next(DeliveryError("chat 503"))
    svc = build_distributor()
    assert await svc.distribute(sid) is False
    assert len(email.sent) == 1
    assert chat.posted == []
    chat_row = rows(store, DeliveryChannel.CHAT)[0]
    assert chat_row.status == DeliveryStatus.FAILED
    assert chat_row.next_attempt_at == clock.now() + timedelta(seconds=30)

    assert await svc.distribute(sid) is False  # not yet due: nothing happens
    assert chat.attempts == 1

    clock.advance(seconds=31)
    assert await svc.distribute(sid) is True
    assert len(email.sent) == 1
    assert len(chat.posted) == 1
    assert email.attempts == 1  # email never retried


async def test_retries_exhausted_abandoned(build_distributor: Builder, store: FakeStore,
                                           email: MockEmailSender, audit: FakeAudit,
                                           clock: FrozenClock) -> None:
    _, sid = seed_meeting(store)
    email.fail_always(DeliveryError("gmail 503"))
    svc = build_distributor(chat_space_allowlist=[], job_max_attempts=3)
    results = []
    for _ in range(3):
        results.append(await svc.distribute(sid))
        clock.advance(hours=2)
    assert results == [False, False, True]
    row = rows(store)[0]
    assert row.status == DeliveryStatus.ABANDONED
    assert row.attempts == 3
    failed = audit.actions(AuditAction.DELIVERY_FAILED)
    assert len(failed) == 1
    assert failed[0].details["abandoned"] is True
    assert await svc.distribute(sid) is True
    assert email.attempts == 3


async def test_permanent_error_abandons_immediately(build_distributor: Builder,
                                                    store: FakeStore, email: MockEmailSender,
                                                    audit: FakeAudit) -> None:
    _, sid = seed_meeting(store)
    email.fail_next(PermanentDeliveryError("400"))
    assert await build_distributor(chat_space_allowlist=[]).distribute(sid) is True
    assert rows(store)[0].status == DeliveryStatus.ABANDONED
    assert len(audit.actions(AuditAction.DELIVERY_FAILED)) == 1


async def test_backoff_honours_retry_after(build_distributor: Builder, store: FakeStore,
                                           email: MockEmailSender, clock: FrozenClock) -> None:
    from app.core.exceptions import RateLimited

    _, sid = seed_meeting(store)
    email.fail_next(RateLimited("429", retry_after_seconds=600))
    await build_distributor(chat_space_allowlist=[]).distribute(sid)
    assert rows(store)[0].next_attempt_at == clock.now() + timedelta(seconds=600)


async def test_revoked_recipient_rows_suppressed(build_distributor: Builder, store: FakeStore,
                                                 email: MockEmailSender, policy: FakePolicy
                                                 ) -> None:
    _, sid = seed_meeting(store)
    email.fail_next(DeliveryError("503"))
    svc = build_distributor(chat_space_allowlist=[])
    assert await svc.distribute(sid) is False
    policy.deny.add(ORGANIZER)  # access revoked before the retry
    assert await svc.distribute(sid) is True
    assert rows(store)[0].status == DeliveryStatus.SUPPRESSED
    assert email.sent == []


# ------------------------------------------------------------------------- mode gates
@pytest.mark.parametrize(("kw", "reason"), [
    ({"delivery_enabled": False}, "delivery disabled"),
    ({"dry_run": True}, "dry run"),
    ({"mode": OperatingMode.PREVIEW}, "does not allow external delivery"),
    ({"mode": OperatingMode.READ_ONLY}, "does not allow external delivery"),
    ({"mode": OperatingMode.MOCK}, "does not allow external delivery"),
])
async def test_suppressed_modes(build_distributor: Builder, store: FakeStore,
                                email: MockEmailSender, chat: MockChatSender, audit: FakeAudit,
                                kw: dict[str, object], reason: str) -> None:
    _, sid = seed_meeting(store, status=SummaryStatus.APPROVED)
    assert await build_distributor(**kw).distribute(sid) is True
    assert email.sent == []
    assert chat.posted == []
    assert {d.status for d in rows(store)} == {DeliveryStatus.SUPPRESSED}
    assert len(rows(store)) == 2
    supp = audit.actions(AuditAction.DELIVERY_SUPPRESSED)
    assert len(supp) == 2
    assert all(reason in r.details["reason"] for r in supp)


async def test_channel_switches(build_distributor: Builder, store: FakeStore,
                                email: MockEmailSender, chat: MockChatSender) -> None:
    _, sid = seed_meeting(store)
    assert await build_distributor(chat_enabled=False).distribute(sid)
    assert len(email.sent) == 1
    assert chat.posted == []
    assert rows(store, DeliveryChannel.CHAT)[0].status == DeliveryStatus.SUPPRESSED
    _, sid2 = seed_meeting(store)
    assert await build_distributor(email_enabled=False).distribute(sid2)
    assert len(email.sent) == 1
    assert len(chat.posted) == 1


# ---------------------------------------------------------------------- transcript link
async def test_transcript_link_only_for_authorized_recipient(build_distributor: Builder,
                                                             store: FakeStore,
                                                             email: MockEmailSender,
                                                             chat: MockChatSender,
                                                             policy: FakePolicy) -> None:
    policy.transcript_viewers = {ORGANIZER}
    _, sid = seed_meeting(store)
    await build_distributor(recipient_policy="ORGANIZER_AND_INTERNAL_ATTENDEES").distribute(sid)
    by_to = {m.to[0]: m for m in email.sent}
    assert DOCS_URL in by_to[ORGANIZER].html_body
    assert DOCS_URL not in by_to[ATTENDEE].html_body
    assert DOCS_URL not in by_to[ATTENDEE].text_body
    assert all(DOCS_URL not in m.text for m in chat.posted)


async def test_non_google_transcript_url_never_linked(build_distributor: Builder,
                                                      store: FakeStore,
                                                      email: MockEmailSender) -> None:
    _, sid = seed_meeting(store, transcript_url="https://evil.example.com/doc")
    await build_distributor(chat_space_allowlist=[]).distribute(sid)
    assert "evil.example.com" not in email.sent[0].html_body


async def test_chat_request_id_deterministic(build_distributor: Builder, store: FakeStore,
                                             chat: MockChatSender) -> None:
    from app.integrations.google_chat.sender import request_id_for

    _, sid = seed_meeting(store)
    await build_distributor().distribute(sid)
    row = rows(store, DeliveryChannel.CHAT)[0]
    assert chat.posted[0].request_id == request_id_for(row.idempotency_key)
    assert chat.posted[0].thread_key
    assert chat.posted[0].thread_key.startswith("orca-recap-")


def test_make_settings_sanity() -> None:
    s = make_settings()
    assert s.delivery_enabled
    assert s.mode == OperatingMode.PRODUCTION
