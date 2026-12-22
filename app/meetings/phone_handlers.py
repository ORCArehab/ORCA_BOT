"""Phone dial-in transcription: PHONE_DIAL_IN, TRANSCRIBE_RECORDING, CHECK_TRANSCRIPTION.

The bot calls the meeting's Google Meet dial-in number, enters the PIN, announces that it is
recording, and stays silent until the meeting ends (Twilio ``TimeLimit``). The recording is
moved to a private GCS bucket, deleted at Twilio, transcribed by Cloud Speech-to-Text (batch,
diarized) and fed into the normal ANALYZE_MEETING pipeline as a ``PHONE_STT`` transcript ref.

Safety:
* at-most-once dialing: the ``phone_sessions`` row is claimed (DIALING) before the call request;
  an unknown outcome (timeout) becomes UNCONFIRMED and is never redialed;
* every call is gated by ``settings.phone_dialin_enabled`` + ``capabilities.join_by_phone`` +
  the sensitivity allowlist + the dialed-number prefix allowlist;
* the dial-in number/PIN are re-read from the calendar at dial time and never stored or logged.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.exceptions import OrcaError, TelephonyOutcomeUnknown
from app.domain.enums import (
    AuditAction,
    ConferencePlatform,
    JobType,
    MeetingState,
    OperatingMode,
    PhoneSessionStatus,
    TranscriptSourceKind,
)
from app.domain.models import CalendarEvent, TranscriptRef
from app.integrations.telephony.twiml import listen_twiml, send_digits
from app.meetings.common import InvalidJobPayload, require_instance_id
from app.meetings.constants import key_analyze
from app.meetings.lifecycle_service import MeetingLifecycle, append_audit, commit, state_of
from app.workers.jobs import JobContext

if TYPE_CHECKING:
    from app.container import Container
    from app.database.models import MeetingInstance
    from app.domain.ports import UnitOfWork

logger = logging.getLogger(__name__)

S = MeetingState
P = PhoneSessionStatus
DIALABLE = frozenset({S.SCHEDULED, S.IN_PROGRESS})
PHONE_READY_FROM = frozenset({S.SCHEDULED, S.IN_PROGRESS, S.AWAITING_TRANSCRIPT})
INACTIVE = frozenset({S.CANCELLED, S.SKIPPED, S.COMPLETED})
STATUS_CALLBACK_PATH = "/webhooks/twilio/call-status"
RECORDING_CALLBACK_PATH = "/webhooks/twilio/recording"
# Twilio RecordingSid (RE...) or a RingCentral phone-agent recording id (rr...).
_RECORDING_SID_RE = re.compile(r"^(RE|rr)[0-9a-f]{32}$")
MIN_CALL_SECONDS = 120


def phone_enabled(c: Container) -> bool:
    return bool(c.capabilities.join_by_phone and (
        c.settings.phone_dialin_enabled or c.settings.mode == OperatingMode.MOCK))


def sensitivity_allowed(c: Container, instance: MeetingInstance) -> bool:
    return instance.sensitivity in set(c.settings.phone_dialin_sensitivities)


def number_allowed(c: Container, number: str) -> bool:
    return any(number.startswith(p) for p in c.settings.phone_dialin_allowed_prefixes)


def key_phone_dial(instance_id: UUID, start_epoch: int) -> str:
    return f"phone-dial:{instance_id}:{start_epoch}"


def key_transcribe(recording_sid: str) -> str:
    return f"transcribe:{recording_sid}"


def key_check_stt(instance_id: UUID, n: int) -> str:
    return f"check-stt:{instance_id}:{n}"


def callback_url(c: Container, path: str) -> str:
    return c.settings.public_base_url.rstrip("/") + path


# ---------------------------------------------------------------------------------------------
# Scheduling (called from PROCESS_INVITATION phase 3, inside its transaction)
# ---------------------------------------------------------------------------------------------


async def maybe_schedule_dial_in(ctx: JobContext, uow: UnitOfWork, instance: MeetingInstance,
                                 event: CalendarEvent) -> bool:
    c = ctx.container
    if not phone_enabled(c) or state_of(instance) != S.SCHEDULED:
        return False
    if not event.dial_in_number:  # the PIN is not carried in job payloads
        logger.info("phone dial-in not scheduled: event has no dial-in number",
                    extra={"meeting_instance_id": str(instance.id)})
        return False
    if not sensitivity_allowed(c, instance):
        logger.info("phone dial-in not scheduled: sensitivity not allowed",
                    extra={"meeting_instance_id": str(instance.id),
                           "sensitivity": str(instance.sensitivity)})
        return False
    start, end = instance.start_time, instance.end_time
    if start is None or end is None or end <= c.clock.now():
        return False
    run_after = start + timedelta(seconds=max(0, c.settings.phone_join_offset_seconds))
    await ctx.enqueuer.enqueue(
        uow, JobType.PHONE_DIAL_IN, key_phone_dial(instance.id, int(start.timestamp())),
        meeting_instance_id=instance.id, payload={"start": start.isoformat()},
        run_after=run_after, max_attempts=3,
    )
    return True


# ---------------------------------------------------------------------------------------------
# PHONE_DIAL_IN
# ---------------------------------------------------------------------------------------------


async def _set_session(c: Container, iid: UUID, status: PhoneSessionStatus, *,
                       error_code: str | None = None,
                       audit: AuditAction | None = None) -> None:
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        if session is None:
            return
        session.status = status
        session.error_code = error_code
        if audit is not None:
            await append_audit(uow, c.clock, audit, instance_id=session.meeting_instance_id,
                               target=session.call_sid,
                               details={"status": str(status), "error_code": error_code})
        await commit(uow)


async def handle_phone_dial_in(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    if not phone_enabled(c):
        logger.info("phone dial-in disabled; job ignored", extra={"meeting_instance_id": str(iid)})
        return
    now = c.clock.now()

    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid)
        if inst is None or state_of(inst) not in DIALABLE:
            return
        expected = ctx.job.payload.get("start")
        if inst.start_time is None or (expected and inst.start_time.isoformat() != expected):
            logger.info("phone dial-in job superseded (meeting rescheduled)",
                        extra={"meeting_instance_id": str(iid)})
            return
        if inst.end_time is None or now >= inst.end_time:
            logger.info("phone dial-in skipped: meeting already over",
                        extra={"meeting_instance_id": str(iid)})
            return
        if not sensitivity_allowed(c, inst):
            return
        end_time = inst.end_time
        event_id = inst.calendar_event_id
        session = await uow.phone_sessions.get_for_instance(iid)
        if session is not None and session.status != P.PENDING:
            return  # at most one call per instance

    # Fresh dial-in coordinates (never persisted, never logged).
    event = await c.calendar.get_event(event_id)
    if event is None or not event.dial_in_number or not event.dial_in_pin:
        logger.info("phone dial-in skipped: no dial-in number on the event",
                    extra={"meeting_instance_id": str(iid)})
        return
    if not number_allowed(c, event.dial_in_number):
        logger.warning("phone dial-in refused: number prefix not allowed",
                       extra={"meeting_instance_id": str(iid)})
        async with c.uow_factory() as uow:
            await append_audit(uow, c.clock, AuditAction.CONFIG_VIOLATION, instance_id=iid,
                               details={"reason": "dial_in_prefix_not_allowed"})
            await commit(uow)
        return
    try:
        if event.conference_platform == ConferencePlatform.RINGCENTRAL_VIDEO:
            digits = send_digits(c.settings.phone_rcv_send_digits_template, event.dial_in_pin,
                                 password=event.dial_in_password,
                                 password_template=c.settings.phone_rcv_password_digits_template)
        else:
            digits = send_digits(c.settings.phone_send_digits_template, event.dial_in_pin)
    except ValueError as exc:
        raise InvalidJobPayload("invalid dial-in PIN or send-digits template") from exc

    # Claim (at-most-once): DIALING is committed before the call request.
    async with c.uow_factory() as uow:
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is None or state_of(inst) not in DIALABLE:
            return
        session, _ = await uow.phone_sessions.create(iid)
        if session.status != P.PENDING:
            return
        call_key = str(session.id)
        session.status = P.DIALING
        session.error_code = None
        await commit(uow)

    overrun = timedelta(minutes=max(0, c.settings.phone_max_overrun_minutes))
    limit = int((end_time + overrun - now).total_seconds())
    limit = max(MIN_CALL_SECONDS, min(limit, c.settings.phone_max_call_minutes * 60))
    twiml = listen_twiml(announcement=c.settings.phone_announcement,
                         voice=c.settings.phone_announcement_voice,
                         announce_delay_seconds=c.settings.phone_announce_delay_seconds,
                         listen_seconds=limit)
    try:
        call_sid = await c.telephony.place_call(
            to=event.dial_in_number, send_digits=digits, twiml=twiml,
            time_limit_seconds=limit,
            status_callback=callback_url(c, STATUS_CALLBACK_PATH),
            recording_callback=callback_url(c, RECORDING_CALLBACK_PATH), call_key=call_key)
    except TelephonyOutcomeUnknown:
        await _set_session(c, iid, P.UNCONFIRMED, error_code="call_outcome_unknown",
                           audit=AuditAction.PHONE_CALL_FAILED)
        return
    except OrcaError as exc:
        if exc.retryable and ctx.job.attempts < ctx.job.max_attempts:
            await _set_session(c, iid, P.PENDING, error_code=exc.code)
            raise
        await _set_session(c, iid, P.FAILED, error_code=exc.code,
                           audit=AuditAction.PHONE_CALL_FAILED)
        return
    except Exception:
        await _set_session(c, iid, P.PENDING, error_code="unexpected_error")
        raise
    finally:
        del digits

    lifecycle = MeetingLifecycle(c.clock)
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        if session is not None:
            session.call_sid = call_sid
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if inst is not None and state_of(inst) == S.SCHEDULED:
            await lifecycle.transition(uow, inst, S.IN_PROGRESS, reason="bot_dialed_in")
        await append_audit(uow, c.clock, AuditAction.PHONE_CALL_PLACED, instance_id=iid,
                           target=call_sid, details={"time_limit_seconds": limit})
        await commit(uow)
    logger.info("phone dial-in call placed",
                extra={"meeting_instance_id": str(iid), "call_sid": call_sid})


# ---------------------------------------------------------------------------------------------
# TRANSCRIBE_RECORDING
# ---------------------------------------------------------------------------------------------


async def _delete_twilio_recording(c: Container, iid: UUID, recording_sid: str) -> bool:
    try:
        await c.telephony.delete_recording(recording_sid)
    except OrcaError as exc:
        logger.warning("provider recording delete failed; will retry",
                       extra={"meeting_instance_id": str(iid), "error_code": exc.code})
        return False
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        if session is not None and not session.recording_deleted:
            session.recording_deleted = True
            await append_audit(uow, c.clock, AuditAction.RECORDING_DELETED,
                               instance_id=session.meeting_instance_id, target=recording_sid,
                               details={"location": c.telephony.provider})
            await commit(uow)
    return True


async def handle_transcribe_recording(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    recording_sid = str(ctx.job.payload.get("recording_sid") or "")
    if not _RECORDING_SID_RE.match(recording_sid):
        raise InvalidJobPayload("payload.recording_sid is not a recording id")

    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        inst = await uow.meetings.get_instance(iid)
        if session is None or session.recording_sid != recording_sid:
            return
        if session.stt_operation:
            await ctx.enqueuer.enqueue(uow, JobType.CHECK_TRANSCRIPTION, key_check_stt(iid, 1),
                                       meeting_instance_id=iid, payload={"n": 1})
            await commit(uow)
            return
        inactive = inst is None or inst.deleted_at is not None or state_of(inst) in INACTIVE
        stored_audio = session.audio_uri  # RingCentral: the agent already uploaded it
        if inactive:
            session.status = P.FAILED
            session.error_code = "meeting_inactive"
            await commit(uow)

    if inactive:  # cancelled/skipped meanwhile: do not transcribe, just delete the audio
        await _delete_twilio_recording(c, iid, recording_sid)
        await _delete_audio(c, iid, stored_audio)
        return

    if stored_audio:
        job = await c.speech.submit_uri(audio_uri=stored_audio,
                                        object_name=f"{iid}/{recording_sid}")
    else:
        audio, content_type = await c.telephony.download_recording(recording_sid)
        ext = "wav" if content_type == "audio/wav" else "mp3"
        try:
            job = await c.speech.submit(object_name=f"{iid}/{recording_sid}.{ext}",
                                        audio=audio, content_type=content_type)
        finally:
            del audio

    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        if session is None:
            return
        session.audio_uri = job.audio_uri
        session.stt_operation = job.operation_name
        session.status = P.TRANSCRIBING
        session.error_code = None
        await ctx.enqueuer.enqueue(
            uow, JobType.CHECK_TRANSCRIPTION, key_check_stt(iid, 1), meeting_instance_id=iid,
            payload={"n": 1},
            run_after=c.clock.now() + timedelta(seconds=max(5, c.settings.speech_poll_seconds)))
        await commit(uow)

    # The private bucket now holds the audio: remove the provider's copy right away.
    await _delete_twilio_recording(c, iid, recording_sid)


async def transcribe_failed(ctx: JobContext, error: OrcaError) -> None:
    iid = ctx.job.meeting_instance_id
    if iid is not None:
        await _set_session(ctx.container, iid, P.FAILED, error_code=error.code,
                           audit=AuditAction.PHONE_CALL_FAILED)


# ---------------------------------------------------------------------------------------------
# CHECK_TRANSCRIPTION
# ---------------------------------------------------------------------------------------------


async def _delete_audio(c: Container, iid: UUID, audio_uri: str | None) -> None:
    if not audio_uri:
        return
    try:
        await c.speech.delete(audio_uri)
    except OrcaError as exc:
        logger.warning("audio object delete failed (bucket lifecycle will remove it)",
                       extra={"meeting_instance_id": str(iid), "error_code": exc.code})
        return
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        if session is not None and session.audio_uri == audio_uri:
            session.audio_uri = None
            await append_audit(uow, c.clock, AuditAction.RECORDING_DELETED,
                               instance_id=session.meeting_instance_id,
                               details={"location": "gcs_audio"})
            await commit(uow)


async def handle_check_transcription(ctx: JobContext) -> None:
    c = ctx.container
    iid = require_instance_id(ctx)
    n = int(ctx.job.payload.get("n") or 1)
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid)
        if session is None or session.status != P.TRANSCRIBING or not session.stt_operation:
            return
        operation = session.stt_operation
        audio_uri = session.audio_uri
        recording_sid = session.recording_sid
        recording_deleted = session.recording_deleted
        started_at = session.call_started_at
        ended_at = session.call_ended_at
        anchor = session.call_ended_at or session.created_at

    if recording_sid and not recording_deleted:
        await _delete_twilio_recording(c, iid, recording_sid)

    status = await c.speech.poll(operation)
    now = c.clock.now()
    if not status.done:
        if now >= anchor + timedelta(minutes=c.settings.speech_max_wait_minutes):
            await _set_session(c, iid, P.FAILED, error_code="stt_timeout",
                               audit=AuditAction.PHONE_CALL_FAILED)
            await _delete_audio(c, iid, audio_uri)
            return
        async with c.uow_factory() as uow:
            await ctx.enqueuer.enqueue(
                uow, JobType.CHECK_TRANSCRIPTION, key_check_stt(iid, n + 1),
                meeting_instance_id=iid, payload={"n": n + 1},
                run_after=now + timedelta(seconds=max(5, c.settings.speech_poll_seconds)))
            await commit(uow)
        return
    if status.error or not status.result_uri:
        await _set_session(c, iid, P.FAILED, error_code=(status.error or "no_result")[:64],
                           audit=AuditAction.PHONE_CALL_FAILED)
        await _delete_audio(c, iid, audio_uri)
        return

    lifecycle = MeetingLifecycle(c.clock)
    async with c.uow_factory() as uow:
        session = await uow.phone_sessions.get_for_instance(iid, for_update=True)
        inst = await uow.meetings.get_instance(iid, for_update=True)
        if session is None or inst is None:
            return
        session.result_uri = status.result_uri
        session.status = P.TRANSCRIBED
        if state_of(inst) in PHONE_READY_FROM:
            ref = TranscriptRef(source=TranscriptSourceKind.PHONE_STT,
                                transcript_name=status.result_uri, state="TRANSCRIBED",
                                start_time=started_at or inst.start_time, end_time=ended_at)
            await uow.transcripts.upsert_ref(iid, ref)
            await lifecycle.transition(uow, inst, S.TRANSCRIPT_READY,
                                       reason="phone_transcript_ready")
            await ctx.enqueuer.enqueue(uow, JobType.ANALYZE_MEETING,
                                       key_analyze(iid, status.result_uri),
                                       meeting_instance_id=iid)
        else:
            logger.info("phone transcript ready but meeting moved on; not analyzed",
                        extra={"meeting_instance_id": str(iid), "state": str(state_of(inst))})
        await commit(uow)
    await _delete_audio(c, iid, audio_uri)
