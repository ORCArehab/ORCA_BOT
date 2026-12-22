"""phone dial-in transcription

* new table ``phone_sessions`` (one bot phone call per meeting instance; identifiers and
  storage URIs only — never the dial-in number, PIN, audio or transcript text);
* enum CHECK constraints widened: JobType (+PHONE_DIAL_IN, TRANSCRIBE_RECORDING,
  CHECK_TRANSCRIPTION), TranscriptSourceKind (+PHONE_STT), AuditAction (+PHONE_CALL_PLACED,
  PHONE_CALL_ENDED, PHONE_CALL_FAILED, RECORDING_DELETED).

Downgrade drops the table and restores the original constraints (it fails if rows still use
the new values — delete them first; never run against production from a dev machine).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16 23:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "orca_ai"

JOB_TYPES_V1 = ("CALENDAR_SYNC", "PROCESS_INVITATION", "ENSURE_MEET_SUBSCRIPTION",
                "HANDLE_MEET_EVENT", "CHECK_TRANSCRIPT", "ANALYZE_MEETING",
                "DISTRIBUTE_SUMMARY", "RENEW_SUBSCRIPTIONS", "RETENTION_SWEEP")
JOB_TYPES_V2 = (*JOB_TYPES_V1, "PHONE_DIAL_IN", "TRANSCRIBE_RECORDING", "CHECK_TRANSCRIPTION")

SOURCES_V1 = ("MEET_API", "DOCS_ATTACHMENT", "MOCK")
SOURCES_V2 = (*SOURCES_V1, "PHONE_STT")

AUDIT_V1 = ("INVITATION_RECEIVED", "INVITATION_ACCEPTED", "INVITATION_REJECTED",
            "MEETING_STATE_CHANGED", "TRANSCRIPT_ACCESSED", "TRANSCRIPT_ACCESS_DENIED",
            "TRANSCRIPT_PURGED", "AI_ANALYSIS_STARTED", "AI_ANALYSIS_COMPLETED",
            "AI_ANALYSIS_FAILED", "SUMMARY_VIEWED", "SUMMARY_APPROVED", "SUMMARY_REJECTED",
            "DELIVERY_SENT", "DELIVERY_FAILED", "DELIVERY_SUPPRESSED", "RECIPIENT_DENIED",
            "ACCESS_DENIED", "WEBHOOK_REJECTED", "DATA_DELETED", "CONFIG_VIOLATION")
AUDIT_V2 = (*AUDIT_V1, "PHONE_CALL_PLACED", "PHONE_CALL_ENDED", "PHONE_CALL_FAILED",
            "RECORDING_DELETED")

PHONE_STATUSES = ("PENDING", "DIALING", "IN_CALL", "ENDED", "TRANSCRIBING", "TRANSCRIBED",
                  "FAILED", "UNCONFIRMED")

# (table, column, constraint name)
_JOB = ("processing_jobs", "job_type", "ck_processing_jobs_jobtype")
_SRC = ("meeting_transcripts", "source", "ck_meeting_transcripts_transcriptsourcekind")
_AUD = ("audit_events", "action", "ck_audit_events_auditaction")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _swap(spec: tuple[str, str, str], values: Sequence[str]) -> None:
    table, column, name = spec
    op.drop_constraint(op.f(name), table, schema=SCHEMA, type_="check")
    op.create_check_constraint(op.f(name), table, _in(column, values), schema=SCHEMA)


def upgrade() -> None:
    _swap(_JOB, JOB_TYPES_V2)
    _swap(_SRC, SOURCES_V2)
    _swap(_AUD, AUDIT_V2)
    op.create_table(
        "phone_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("meeting_instance_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("call_sid", sa.String(length=64), nullable=True),
        sa.Column("recording_sid", sa.String(length=64), nullable=True),
        sa.Column("recording_deleted", sa.Boolean(), nullable=False),
        sa.Column("audio_uri", sa.String(length=1024), nullable=True),
        sa.Column("stt_operation", sa.String(length=512), nullable=True),
        sa.Column("result_uri", sa.String(length=1024), nullable=True),
        sa.Column("call_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("call_ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.CheckConstraint(_in("status", PHONE_STATUSES),
                           name=op.f("ck_phone_sessions_phonesessionstatus")),
        sa.ForeignKeyConstraint(["meeting_instance_id"], [f"{SCHEMA}.meeting_instances.id"],
                                name=op.f("fk_phone_sessions_meeting_instance_id_meeting_instances"),
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_phone_sessions")),
        sa.UniqueConstraint("meeting_instance_id",
                            name=op.f("uq_phone_sessions_meeting_instance_id")),
        sa.UniqueConstraint("call_sid", name=op.f("uq_phone_sessions_call_sid")),
        sa.UniqueConstraint("recording_sid", name=op.f("uq_phone_sessions_recording_sid")),
        schema=SCHEMA,
    )
    op.create_index(op.f("ix_orca_ai_phone_sessions_status"), "phone_sessions", ["status"], schema=SCHEMA)


def downgrade() -> None:
    op.drop_index(op.f("ix_orca_ai_phone_sessions_status"), table_name="phone_sessions", schema=SCHEMA)
    op.drop_table("phone_sessions", schema=SCHEMA)
    _swap(_AUD, AUDIT_V1)
    _swap(_SRC, SOURCES_V1)
    _swap(_JOB, JOB_TYPES_V1)
