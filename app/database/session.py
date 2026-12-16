"""Async engine + Unit-of-Work factory (Agent 3).

``create_uow_factory(settings)`` is the single entry point the DI container calls::

    engine, uow_factory = create_uow_factory(settings, clock=clock)
    async with uow_factory() as uow:
        ...
        await uow.commit()

URL handling
------------
* ``postgresql://`` / ``postgres://`` URLs are normalised to ``postgresql+asyncpg://``.
* Cloud SQL unix sockets: ``postgresql+asyncpg://USER:PASS@/DB?host=/cloudsql/PROJECT:REGION:INST``
  (asyncpg treats a directory ``host`` as a unix-socket directory).
* libpq ``sslmode=`` is translated to asyncpg ``ssl=``.
* The URL (which may contain a password) is never logged; ``safe_database_url`` renders it with
  the password masked for diagnostics.

Schema handling
---------------
ORM metadata is bound to the schema ``orca_ai``. When ``settings.database_schema`` differs, a
``schema_translate_map`` rewrites every table reference at compile time. Each connection also
gets ``search_path`` = the configured schema (defence in depth for unqualified SQL).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.clock import SystemClock
from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.database.models import SCHEMA
from app.database.repositories.base import RepositoryOptions
from app.domain.ports import Clock, UnitOfWork

logger = logging.getLogger(__name__)

_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def validate_schema_name(schema: str) -> str:
    """Only plain lower-case identifiers are accepted (they are interpolated into DDL)."""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ConfigurationError(
            "ORCA_DATABASE_SCHEMA must be a lower-case SQL identifier ([a-z_][a-z0-9_]*)"
        )
    return schema


def normalize_database_url(raw: str) -> URL:
    """Parse and normalise a database URL for SQLAlchemy + asyncpg."""
    try:
        url = make_url(raw)
    except Exception as exc:  # pragma: no cover - message must not echo the URL
        raise ConfigurationError("ORCA_DATABASE_URL is not a valid database URL") from exc
    if url.drivername in ("postgresql", "postgres", "postgresql+psycopg2", "postgresql+psycopg"):
        url = url.set(drivername="postgresql+asyncpg")
    if url.drivername != "postgresql+asyncpg":
        raise ConfigurationError("ORCA_DATABASE_URL must be a PostgreSQL URL (asyncpg driver)")
    query = dict(url.query)
    if "sslmode" in query:
        query["ssl"] = query.pop("sslmode")
        url = url.set(query=query)
    return url


def safe_database_url(raw: str) -> str:
    """Render a URL for logs/diagnostics with the password masked."""
    try:
        return normalize_database_url(raw).render_as_string(hide_password=True)
    except ConfigurationError:
        return "<invalid database url>"


def schema_translate_map(schema: str) -> dict[str | None, str | None] | None:
    schema = validate_schema_name(schema)
    return None if schema == SCHEMA else {SCHEMA: schema}


def create_engine_from_settings(settings: Settings, **overrides: Any) -> AsyncEngine:
    """Create the async engine (pool sized from settings). Does not connect."""
    schema = validate_schema_name(settings.database_schema)
    url = normalize_database_url(settings.database_url.get_secret_value())
    execution_options: dict[str, Any] = {}
    translate = schema_translate_map(schema)
    if translate:
        execution_options["schema_translate_map"] = translate
    kwargs: dict[str, Any] = {
        "pool_size": settings.db_pool_size,
        "max_overflow": settings.db_max_overflow,
        "pool_pre_ping": True,
        "pool_recycle": 1800,
        "pool_timeout": 30,
        "connect_args": {
            "server_settings": {
                "search_path": schema,
                "application_name": settings.service_name[:63],
                # Fail fast instead of piling up on a locked row / stuck statement.
                "lock_timeout": "10000",
                "statement_timeout": "60000",
                "idle_in_transaction_session_timeout": "120000",
            },
            "timeout": 15,
        },
    }
    if execution_options:
        kwargs["execution_options"] = execution_options
    kwargs.update(overrides)
    logger.info(
        "database engine configured",
        extra={
            "db_host": url.host or "unix-socket",
            "db_name": url.database,
            "db_schema": schema,
            "pool_size": settings.db_pool_size,
        },
    )
    return create_async_engine(url, **kwargs)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=True)


def repository_options(settings: Settings) -> RepositoryOptions:
    return RepositoryOptions(
        transcript_persistence=settings.transcript_persistence,
        transcript_retention_days=settings.transcript_retention_days,
        job_max_attempts=settings.job_max_attempts,
    )


class SqlAlchemyUnitOfWorkFactory:
    """Callable producing a fresh ``SqlAlchemyUnitOfWork`` per ``async with`` block."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock | None = None,
        options: RepositoryOptions | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.clock: Clock = clock or SystemClock()
        self.options = options or RepositoryOptions()

    def __call__(self) -> UnitOfWork:
        from app.database.uow import SqlAlchemyUnitOfWork

        return SqlAlchemyUnitOfWork(self.session_factory, clock=self.clock, options=self.options)


def create_uow_factory(
    settings: Settings, *, clock: Clock | None = None, **engine_overrides: Any
) -> tuple[AsyncEngine, SqlAlchemyUnitOfWorkFactory]:
    """Contract factory (ARCHITECTURE §8). ``clock`` is optional (defaults to SystemClock);
    pass the container clock so job due-ness / leases follow FrozenClock in tests."""
    engine = create_engine_from_settings(settings, **engine_overrides)
    factory = SqlAlchemyUnitOfWorkFactory(
        create_session_factory(engine),
        clock=clock,
        options=repository_options(settings),
    )
    return engine, factory


async def check_database(engine: AsyncEngine) -> bool:
    """Readiness probe helper: True when ``SELECT 1`` succeeds. Never raises, never logs URL."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("database readiness check failed", extra={"error_type": type(exc).__name__})
        return False
