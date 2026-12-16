"""CHECK_TRANSCRIPT (polling fallback) and ANALYZE_MEETING handlers.

Transcript text is held in memory only for the duration of the job unless
``settings.transcript_persistence`` allows storing it; it is never logged or audited.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.config import Settings
from app.core.exceptions import (
    AITimeout,
    OrcaError,
    ProviderNotAllowed,
    TranscriptAccessDenied,
    TranscriptNotReady,
    TranscriptUnavailable,
)
from app.domain.enums import (
    AuditAction,
    JobType,
    MeetingState,
    SkipReason,
    SummaryStatus,
    TranscriptPersistence,
)
from app.domain.models import MeetingContext, Transcript, TranscriptRef
from app.meetings.common import (
    fail_instance,
    ref_source_id,
    require_instance_id,
    skip_with_notice,
)
from app.meetings.constants import (
    NOTICE_ACCESS_DENIED,
    NOTICE_NO_TRANSCRIPT,
    NOTICE_PROCESSING_FAILED,
    key_analyze,
    key_check_transcript,
    key_distribute,
)
from app.meetings.lifecycle_service import (
    MeetingLifecycle,
    append_audit,
    commit,
    detached_copy,
    state_of,
    transcript_deadline,
)
from app.workers.jobs import JobContext

if TYPE_CHECKING:
    from app.database.models import MeetingInstance
    from app.domain.ports import UnitOfWork

logger = logging.getLogger(__name__)

S = MeetingState
# AnalysisResult.warnings code emitted by A4 when the transcript looks like a prompt injection:
# such summaries always require human review.
PROMPT_INJECTION_PREFIX = "PROMPT_INJECTION"
# Overall worker bound for one analysis: per-call timeout x attempts x a few calls (chunked
# map/reduce), capped below the Cloud Tasks dispatch deadline / Cloud Run request timeout.
ANALYSIS_CALL_BUDGET = 4
MAX_ANALYSIS_SECONDS = 840.0


def analysis_budget_seconds(settings: Settings) -> float:
    per_call = float(settings.ai_timeout_seconds) * (settings.ai_max_retries + 1)
    return min(per_call * ANALYSIS_CALL_BUDGET, MAX_ANALYSIS_SECONDS)


ANALYZABLE = frozenset({S.TRANSCRIPT_READY, S.PROCESSING})


# ---------------------------------------------------------------------------------------------
# CHECK_TRANSCRIPT
# ---------------------------------------------------------------------------------------------


async def handle_check_transcript(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid)
        if inst is None or state_of(inst) != S.AWAITING_TRANSCRIPT:
            return
        snapshot = detached_copy(inst)
        deadline = inst.transcript_deadline_at or transcript_deadline(
            inst, c.settings.transcript_wait_max_hours, c.clock)

    ref: TranscriptRef | None
    try:
        ref = await c.transcripts.find_transcript(snapshot)
    except TranscriptAccessDenied:
        await skip_with_notice(ctx, iid, allowed_from={S.AWAITING_TRANSCRIPT},
                               skip_reason=SkipReason.TRANSCRIPT_ACCESS_DENIED,
                               notice=NOTICE_ACCESS_DENIED,
                               audit_action=AuditAction.TRANSCRIPT_ACCESS_DENIED)
        return
    except (TranscriptNotReady, TranscriptUnavailable):
        ref = None

    now = c.clock.now()
    if ref is None and now >= deadline:
        await skip_with_notice(ctx, iid, allowed_from={S.AWAITING_TRANSCRIPT},
                               skip_reason=SkipReason.NO_TRANSCRIPT,
                               notice=NOTICE_NO_TRANSCRIPT)
        return

    lifecycle = MeetingLifecycle(c.clock)
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is None or state_of(inst) != S.AWAITING_TRANSCRIPT:
            return
        if ref is not None and not await _bind_ref(ctx, uow, inst, ref):
            ref = None  # the conference belongs to another instance: keep polling
        if ref is not None:
            await uow.transcripts.upsert_ref(iid, ref)
            await lifecycle.transition(uow, inst, S.TRANSCRIPT_READY, reason="transcript_found")
            await ctx.enqueuer.enqueue(uow, JobType.ANALYZE_MEETING,
                                       key_analyze(iid, ref_source_id(ref)),
                                       meeting_instance_id=iid)
        else:
            interval = max(1, c.settings.transcript_poll_interval_minutes) * 60
            next_at = min(now + timedelta(seconds=interval), deadline)
            bucket = int(next_at.timestamp()) // interval
            await ctx.enqueuer.enqueue(uow, JobType.CHECK_TRANSCRIPT,
                                       key_check_transcript(iid, bucket),
                                       meeting_instance_id=iid, run_after=next_at)
        await commit(uow)


async def _bind_ref(ctx: JobContext, uow: UnitOfWork, inst: MeetingInstance,
                    ref: TranscriptRef) -> bool:
    """Bind the ref's conference record to this instance. False when the record is bound to
    another instance (or this instance is bound to a different record): do not process."""
    name = ref.conference_record_name
    if not name:
        return True
    if inst.conference_record_name not in (None, name):
        logger.info("transcript ref belongs to a different conference; ignored",
                    extra={"meeting_instance_id": str(inst.id)})
        return False
    if await uow.meetings.bind_conference_record(inst, name):
        return True
    await append_audit(uow, ctx.container.clock, AuditAction.TRANSCRIPT_ACCESS_DENIED,
                       instance_id=inst.id,
                       details={"reason": "conference_bound_to_other_instance"})
    logger.warning("conference record bound to another instance; transcript not processed",
                   extra={"meeting_instance_id": str(inst.id)})
    return False


async def check_transcript_failed(ctx: JobContext, error: OrcaError) -> None:
    iid = ctx.job.meeting_instance_id
    if iid is not None:
        await fail_instance(ctx.container, iid, allowed_from={S.AWAITING_TRANSCRIPT},
                            error_code=error.code, job_type=str(ctx.job.job_type),
                            notice=NOTICE_PROCESSING_FAILED)


# ---------------------------------------------------------------------------------------------
# ANALYZE_MEETING
# ---------------------------------------------------------------------------------------------


def _transcript_sha256(transcript: Transcript) -> str:
    return hashlib.sha256(transcript.text.encode("utf-8")).hexdigest()


async def handle_analyze_meeting(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    lifecycle = MeetingLifecycle(c.clock)

    # 1. Trusted context from the DB (never from the transcript / AI).
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid)
        if inst is None or state_of(inst) not in ANALYZABLE:
            logger.info("analyze skipped: instance not analyzable",
                        extra={"meeting_instance_id": str(iid)})
            return
        ref = await uow.transcripts.get_ref(iid)
        snapshot = detached_copy(inst)
        participants = await uow.meetings.list_participants(iid)
        context = MeetingContext(
            meeting_instance_id=iid, title=inst.title or "(untitled meeting)",
            start=inst.start_time, end=inst.end_time,
            organizer_email=inst.organizer_email or "", attendees=tuple(participants),
            sensitivity=inst.sensitivity, timezone=c.settings.default_timezone,
        )

    # 2. Retrieve the transcript (authorized access check happens at Google).
    deny_from = {S.TRANSCRIPT_READY, S.PROCESSING}
    try:
        if ref is None:
            ref = await c.transcripts.find_transcript(snapshot)
            if ref is None:
                raise TranscriptNotReady("transcript reference not available yet")
        # The service may fall back to another source for this instance (e.g. Meet REST
        # denies a bot that never joined, but the event's transcript Doc is readable).
        transcript = await c.transcripts.fetch(ref, instance=snapshot)
        ref = transcript.ref  # persist the source actually read
    except TranscriptAccessDenied:
        await skip_with_notice(ctx, iid, allowed_from=deny_from,
                               skip_reason=SkipReason.TRANSCRIPT_ACCESS_DENIED,
                               notice=NOTICE_ACCESS_DENIED,
                               audit_action=AuditAction.TRANSCRIPT_ACCESS_DENIED)
        return
    except TranscriptUnavailable:
        await skip_with_notice(ctx, iid, allowed_from=deny_from,
                               skip_reason=SkipReason.NO_TRANSCRIPT,
                               notice=NOTICE_NO_TRANSCRIPT)
        return

    access_details = {"source": str(ref.source), "segment_count": len(transcript.segments)}
    now = c.clock.now()

    # 3a. READ_ONLY (run_ai disabled): verified access, stop before AI.
    if not c.capabilities.run_ai:
        async with c.uow_factory() as uow:
            inst = await uow.meetings.get_instance(iid, for_update=True)
            if inst is None or state_of(inst) not in ANALYZABLE:
                return
            await uow.transcripts.upsert_ref(iid, ref)
            await append_audit(uow, c.clock, AuditAction.TRANSCRIPT_ACCESSED, instance_id=iid,
                               details=access_details)
            await lifecycle.transition(uow, inst, S.SKIPPED, reason="run_ai_disabled",
                                       skip_reason=str(SkipReason.MODE_DISABLED))
            await commit(uow)
        return

    # 3b. Mark PROCESSING and persist per policy.
    sha = _transcript_sha256(transcript)
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is None:
            return
        st = state_of(inst)
        if st == S.TRANSCRIPT_READY:
            await lifecycle.transition(uow, inst, S.PROCESSING, reason="analysis_started")
        elif st != S.PROCESSING:
            return
        await uow.transcripts.upsert_ref(iid, ref)
        policy = c.settings.transcript_persistence
        if policy == TranscriptPersistence.TEMPORARY:
            await uow.transcripts.store_content(
                iid, transcript,
                expires_at=now + timedelta(days=c.settings.transcript_retention_days))
        elif policy == TranscriptPersistence.PERSISTENT:
            await uow.transcripts.store_content(
                iid, transcript,
                expires_at=now + timedelta(days=c.settings.summary_retention_days))
        await append_audit(uow, c.clock, AuditAction.TRANSCRIPT_ACCESSED, instance_id=iid,
                           details=access_details)
        await append_audit(uow, c.clock, AuditAction.AI_ANALYSIS_STARTED, instance_id=iid,
                           details={"attempt": ctx.job.attempts})
        await commit(uow)

    # 4. AI analysis (no DB transaction open).
    try:
        async with asyncio.timeout(analysis_budget_seconds(c.settings)):
            result = await c.analyzer.analyze(transcript, context)
    except TimeoutError as exc:
        # Defense in depth: the analyzer enforces per-call timeouts, but the worker (and the
        # Cloud Tasks request carrying it) must never hang on a misbehaving provider.
        raise AITimeout("AI analysis exceeded the worker time budget") from exc
    except ProviderNotAllowed:
        # Provider not approved for this sensitivity (e.g. HR/CLINICAL): policy skip.
        await skip_with_notice(ctx, iid, allowed_from={S.PROCESSING},
                               skip_reason=SkipReason.POLICY_DENIED,
                               notice=NOTICE_PROCESSING_FAILED,
                               audit_action=AuditAction.AI_ANALYSIS_FAILED,
                               reason="ai_provider_not_allowed")
        return
    finally:
        del transcript

    # 5. Persist the validated summary; route to review or distribution.
    injection_suspected = any(w.startswith(PROMPT_INJECTION_PREFIX) for w in result.warnings)
    approval_required = (c.capabilities.require_approval or c.settings.require_manual_approval
                         or injection_suspected)
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is None or state_of(inst) != S.PROCESSING:
            logger.info("analysis result discarded: instance moved on concurrently",
                        extra={"meeting_instance_id": str(iid)})
            return
        status = SummaryStatus.PENDING_REVIEW if approval_required else SummaryStatus.APPROVED
        summary = await uow.summaries.create(
            iid, result, transcript_sha256=sha,
            expires_at=now + timedelta(days=c.settings.summary_retention_days),
            status=str(status),
        )
        await append_audit(uow, c.clock, AuditAction.AI_ANALYSIS_COMPLETED, instance_id=iid,
                           target=str(summary.id), details={
                               "provider": result.provider, "model": result.model,
                               "prompt_version": result.prompt_version,
                               "input_tokens": result.usage.input_tokens,
                               "output_tokens": result.usage.output_tokens,
                               "chunk_count": result.chunk_count,
                               "warning_count": len(result.warnings),
                               "injection_suspected": injection_suspected,
                           })
        if approval_required:
            await lifecycle.transition(uow, inst, S.PENDING_REVIEW, reason="awaiting_review")
        else:
            await lifecycle.transition(uow, inst, S.DISTRIBUTING, reason="auto_approved")
            await ctx.enqueuer.enqueue(uow, JobType.DISTRIBUTE_SUMMARY,
                                       key_distribute(summary.id), meeting_instance_id=iid,
                                       payload={"summary_id": str(summary.id)})
        await commit(uow)


async def analyze_failed(ctx: JobContext, error: OrcaError) -> None:
    iid = ctx.job.meeting_instance_id
    if iid is not None:
        await fail_instance(ctx.container, iid, allowed_from=ANALYZABLE,
                            error_code=error.code, job_type=str(ctx.job.job_type),
                            audit_action=AuditAction.AI_ANALYSIS_FAILED,
                            notice=NOTICE_PROCESSING_FAILED)
