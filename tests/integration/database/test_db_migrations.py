"""Alembic migrations: round trip, model/migration parity, alternate schema, prod guard."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from a3_db_helpers import A3_URL, run_alembic, sync_url
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.database.models import Base
from app.database.session import create_uow_factory
from app.domain.enums import JobType

pytestmark = pytest.mark.integration
THROWAWAY = "orca_test_a3_migrations"


@pytest.fixture
def throwaway_url(migrated_db: str) -> Iterator[str]:
    admin = create_engine(sync_url(A3_URL, "postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {THROWAWAY} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {THROWAWAY}"))
    url = A3_URL.rsplit("/", 1)[0] + f"/{THROWAWAY}"
    yield url
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {THROWAWAY} WITH (FORCE)"))
    admin.dispose()


def _tables(url: str, schema: str) -> set[str]:
    engine = create_engine(sync_url(url))
    try:
        return set(inspect(engine).get_table_names(schema=schema))
    finally:
        engine.dispose()


def _include_name(name, type_, parents) -> bool:
    if type_ == "schema":
        return name == "orca_ai"
    return not (type_ == "table" and name == "alembic_version")


def _diff(url: str) -> list[object]:
    engine = create_engine(sync_url(url))
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={
                "include_schemas": True,
                "include_name": _include_name,
                "compare_type": True,
                "target_metadata": Base.metadata,
            })
            return list(compare_metadata(ctx, Base.metadata))
    finally:
        engine.dispose()


def test_round_trip_and_models_match_migrations(throwaway_url):
    expected = {t.name for t in Base.metadata.sorted_tables} | {"alembic_version"}
    run_alembic(throwaway_url, "upgrade", "head")
    assert _tables(throwaway_url, "orca_ai") == expected
    assert _diff(throwaway_url) == []  # autogenerate finds nothing: models == migrations
    run_alembic(throwaway_url, "downgrade", "base")
    assert _tables(throwaway_url, "orca_ai") == {"alembic_version"}
    run_alembic(throwaway_url, "upgrade", "head")
    assert _tables(throwaway_url, "orca_ai") == expected
    assert _tables(throwaway_url, "public") == set()  # nothing leaks into public


async def test_alternate_schema_end_to_end(throwaway_url):
    run_alembic(throwaway_url, "upgrade", "head", schema="orca_alt")
    assert "processing_jobs" in _tables(throwaway_url, "orca_alt")
    assert _tables(throwaway_url, "orca_ai") == set()
    settings = Settings(database_url=SecretStr(throwaway_url), database_schema="orca_alt")
    from datetime import UTC, datetime
    engine, factory = create_uow_factory(settings,
                                         clock=FrozenClock(datetime(2026, 12, 1, tzinfo=UTC)))
    try:
        async with factory() as uow:
            _job, created = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "alt-schema-job")
            await uow.commit()
        assert created
    finally:
        await engine.dispose()
    sync = create_engine(sync_url(throwaway_url))
    with sync.connect() as conn:
        n = conn.execute(text("SELECT count(*) FROM orca_alt.processing_jobs")).scalar_one()
    sync.dispose()
    assert n == 1


def test_production_guard(throwaway_url, monkeypatch):
    monkeypatch.setenv("ORCA_ENVIRONMENT", "production")
    with pytest.raises(SystemExit, match="Refusing"):
        run_alembic(throwaway_url, "upgrade", "head")
    assert _tables(throwaway_url, "orca_ai") == set()
    monkeypatch.setenv("ORCA_MIGRATIONS_ALLOW_PRODUCTION", "true")
    run_alembic(throwaway_url, "upgrade", "head")
    assert "meetings" in _tables(throwaway_url, "orca_ai")


def test_check_constraints_enforced(clean_db):
    engine = create_engine(sync_url(clean_db))
    bad = [
        "INSERT INTO orca_ai.processing_jobs (id, job_type, idempotency_key, payload, status,"
        " attempts, max_attempts, run_after, created_at, updated_at) VALUES"
        " (gen_random_uuid(), 'CALENDAR_SYNC', 'k1', '{}', 'BOGUS', 0, 6, now(), now(), now())",
        "INSERT INTO orca_ai.processing_jobs (id, job_type, idempotency_key, payload, status,"
        " attempts, max_attempts, run_after, created_at, updated_at) VALUES"
        " (gen_random_uuid(), 'CALENDAR_SYNC', 'k2', '{}', 'RUNNING', 0, 6, now(), now(), now())",
        "INSERT INTO orca_ai.workspace_subscriptions (id, kind, target_resource, active,"
        " created_at, updated_at) VALUES (gen_random_uuid(), 'OTHER', 't', true, now(), now())",
        "INSERT INTO orca_ai.audit_events (action, actor, details) VALUES ('NOPE', 'a', '{}')",
    ]
    try:
        for sql in bad:
            with engine.connect() as conn, pytest.raises(IntegrityError):
                conn.execute(text(sql))
    finally:
        engine.dispose()
