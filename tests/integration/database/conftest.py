"""Integration fixtures for Agent 3 (database).

DB: ``ORCA_A3_TEST_DATABASE_URL``, else ``TEST_DATABASE_URL``, else (default ``postgresql+asyncpg://orca_dev@127.0.0.1:55432/
orca_test_a3``). Once per session the schema ``orca_ai`` is dropped and rebuilt with the REAL
Alembic migrations (so every test also exercises the migration); every test starts from empty
tables (TRUNCATE). All tests are skipped when the database is unreachable.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import pytest
from a3_db_helpers import A3_URL, run_alembic, sync_url
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.database.models import Base
from app.database.session import SqlAlchemyUnitOfWorkFactory, create_uow_factory

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="session")
def migrated_db() -> Iterator[str]:
    try:
        probe = create_engine(sync_url(A3_URL))
        with probe.connect() as conn:
            conn.execute(text("SELECT 1"))
            conn.execute(text("DROP SCHEMA IF EXISTS orca_ai CASCADE"))
            conn.commit()
        probe.dispose()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"test database unavailable: {type(exc).__name__}")
    run_alembic(A3_URL, "upgrade", "head")
    yield A3_URL
    engine = create_engine(sync_url(A3_URL))
    with engine.connect() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS orca_ai CASCADE"))
        conn.commit()
    engine.dispose()


@pytest.fixture
def clean_db(migrated_db: str) -> str:
    tables = ", ".join(f"orca_ai.{t.name}" for t in Base.metadata.sorted_tables)
    engine = create_engine(sync_url(migrated_db))
    with engine.connect() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        conn.commit()
    engine.dispose()
    return migrated_db


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


@pytest.fixture
def db_settings(clean_db: str) -> Settings:
    return Settings(database_url=SecretStr(clean_db), db_pool_size=5, db_max_overflow=5)


@pytest.fixture
async def engine_and_factory(
    db_settings: Settings, clock: FrozenClock
) -> AsyncIterator[tuple[AsyncEngine, SqlAlchemyUnitOfWorkFactory]]:
    engine, factory = create_uow_factory(db_settings, clock=clock)
    yield engine, factory
    await engine.dispose()


@pytest.fixture
def uow_factory(
    engine_and_factory: tuple[AsyncEngine, SqlAlchemyUnitOfWorkFactory],
) -> SqlAlchemyUnitOfWorkFactory:
    return engine_and_factory[1]
