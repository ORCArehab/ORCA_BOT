"""Unit tests (no database) for URL/schema handling, keys, hashing and model metadata."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.database.models import Base, MeetingInstance, ProcessingJob
from app.database.repositories import (
    delivery_idempotency_key,
    normalize_recipient,
    transcript_sha256,
)
from app.database.repositories.base import clip
from app.database.retention import RetentionReport
from app.database.session import (
    create_engine_from_settings,
    create_uow_factory,
    normalize_database_url,
    safe_database_url,
    schema_translate_map,
    validate_schema_name,
)
from app.domain.enums import DeliveryChannel
from tests.fixtures.synthetic import synthetic_transcript

SECRET_URL = "postgresql://orca_app:s3cr3t-pw@10.0.0.5:5432/orca_ai"


def test_normalize_url_variants():
    assert normalize_database_url(SECRET_URL).drivername == "postgresql+asyncpg"
    assert normalize_database_url("postgres://u@h/db").drivername == "postgresql+asyncpg"
    sock = normalize_database_url(
        "postgresql+asyncpg://orca_app:pw@/orca_ai?host=/cloudsql/proj:us-central1:shared")
    assert sock.query["host"] == "/cloudsql/proj:us-central1:shared"
    assert sock.host is None
    ssl = normalize_database_url("postgresql://u@h/db?sslmode=require")
    assert ssl.query == {"ssl": "require"}
    with pytest.raises(ConfigurationError):
        normalize_database_url("mysql://u@h/db")


def test_safe_url_masks_password():
    rendered = safe_database_url(SECRET_URL)
    assert "s3cr3t-pw" not in rendered
    assert "***" in rendered
    assert safe_database_url("::not a url::") == "<invalid database url>"


@pytest.mark.parametrize("name", ["orca_ai", "orca_ai_staging", "_x1"])
def test_valid_schema_names(name):
    assert validate_schema_name(name) == name


@pytest.mark.parametrize("name", ["Orca", "orca-ai", "orca;drop", "", "1abc", "a" * 64])
def test_invalid_schema_names(name):
    with pytest.raises(ConfigurationError):
        validate_schema_name(name)


def test_schema_translate_map():
    assert schema_translate_map("orca_ai") is None
    assert schema_translate_map("orca_alt") == {"orca_ai": "orca_alt"}


def test_engine_options_and_no_password_in_logs(caplog):
    settings = Settings(database_url=SecretStr(SECRET_URL), database_schema="orca_alt",
                        db_pool_size=3, db_max_overflow=1)
    with caplog.at_level(logging.DEBUG, logger="app.database.session"):
        engine = create_engine_from_settings(settings)
    assert engine.pool.size() == 3
    assert engine.get_execution_options()["schema_translate_map"] == {"orca_ai": "orca_alt"}
    assert "s3cr3t-pw" not in caplog.text
    assert "s3cr3t-pw" not in repr(engine)
    engine.sync_engine.dispose()


def test_create_uow_factory_wires_options():
    settings = Settings(database_url=SecretStr(SECRET_URL), job_max_attempts=9,
                        transcript_retention_days=3)
    engine, factory = create_uow_factory(settings)
    assert factory.options.job_max_attempts == 9
    assert factory.options.transcript_retention_days == 3
    assert factory().__class__.__name__ == "SqlAlchemyUnitOfWork"
    engine.sync_engine.dispose()


def test_delivery_idempotency_key_contract():
    import hashlib

    inst, summ = uuid.uuid4(), uuid.uuid4()
    expected = hashlib.sha256(
        f"{inst}:SUMMARY:{summ}:EMAIL:alex.rivera@orcarehab.com".encode()).hexdigest()
    assert delivery_idempotency_key(inst, "SUMMARY", summ, DeliveryChannel.EMAIL,
                                    "Alex.Rivera@OrcaRehab.com") == expected
    notice = hashlib.sha256(
        f"{inst}:NO_TRANSCRIPT:-:EMAIL:alex.rivera@orcarehab.com".encode()).hexdigest()
    assert delivery_idempotency_key(inst, "NO_TRANSCRIPT", None, DeliveryChannel.EMAIL,
                                    "alex.rivera@orcarehab.com") == notice
    assert normalize_recipient(DeliveryChannel.CHAT, " spaces/AbC ") == "spaces/AbC"


def test_transcript_sha256_is_stable():
    t = synthetic_transcript()
    assert transcript_sha256(t) == transcript_sha256(synthetic_transcript())
    assert len(transcript_sha256(t)) == 64
    assert transcript_sha256(t) != transcript_sha256(synthetic_transcript(segments=2))


def test_clip():
    assert clip(None, 5) is None
    assert clip("abc", 5) == "abc"
    assert clip("abcdefgh", 5) == "abcd…"
    assert len(clip("x" * 3000, 2048)) == 2048


def test_metadata_contract():
    tables = Base.metadata.tables
    assert all(t.schema == "orca_ai" for t in tables.values())
    assert MeetingInstance.__mapper__.version_id_col is MeetingInstance.__table__.c.version
    jobs = ProcessingJob.__table__
    index_names = {ix.name for ix in jobs.indexes}
    assert {"ix_processing_jobs_due", "ix_processing_jobs_lease",
            "ix_processing_jobs_status_run_after"} <= index_names
    ck = {c.name for t in tables.values() for c in t.constraints if c.name and "ck_" in c.name}
    assert "ck_processing_jobs_running_has_lease" in ck
    assert "ck_notification_deliveries_summary_kind_has_summary" in ck
    # every enum column carries a CHECK constraint
    from sqlalchemy import Enum
    for t in tables.values():
        for col in t.columns:
            if isinstance(col.type, Enum):
                assert col.type.create_constraint, (t.name, col.name)


def test_retention_report_as_dict():
    when = datetime(2026, 12, 1, tzinfo=UTC)
    d = RetentionReport(transcripts_purged=1, ran_at=when).as_dict()
    assert d["transcripts_purged"] == 1
    assert d["ran_at"] == when.isoformat()


def test_merge_sensitivity_only_raises():
    from app.database.repositories.meetings import merge_sensitivity
    from app.domain.enums import Sensitivity as S

    assert merge_sensitivity(None, S.STANDARD) == S.STANDARD
    assert merge_sensitivity(S.STANDARD, S.HR) == S.HR
    assert merge_sensitivity(S.HR, S.STANDARD) == S.HR
    assert merge_sensitivity(S.CONFIDENTIAL, S.STANDARD) == S.CONFIDENTIAL
    assert merge_sensitivity(S.HR, S.CLINICAL) == S.HR
    assert merge_sensitivity(S.CONFIDENTIAL, S.CLINICAL) == S.CLINICAL
