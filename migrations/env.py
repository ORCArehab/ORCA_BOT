"""Alembic environment (async, asyncpg) for ORCA AI.

Safety rules:
* The URL comes from ``-x db_url=``, ``ORCA_MIGRATIONS_DATABASE_URL`` or ``ORCA_DATABASE_URL``;
  it is never printed (only host/db with the password masked).
* Refuses to run when ``ORCA_ENVIRONMENT=production`` unless ``-x allow_production=true`` or
  ``ORCA_MIGRATIONS_ALLOW_PRODUCTION=true`` is set explicitly.
* Creates the application schema if missing and keeps ``alembic_version`` INSIDE that schema,
  so the service never writes to ``public`` on a shared instance.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.database.models import SCHEMA, Base

config = context.config
target_metadata = Base.metadata
_x: dict[str, str] = context.get_x_argument(as_dictionary=True)

_TRUE = {"1", "true", "yes", "on"}
_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _schema() -> str:
    schema = (
        _x.get("schema")
        or config.attributes.get("schema")
        or os.environ.get("ORCA_DATABASE_SCHEMA")
        or SCHEMA
    )
    if not _SCHEMA_RE.fullmatch(schema):
        raise SystemExit("Refusing to migrate: invalid schema name")
    return schema


def _guard_production() -> None:
    env = (os.environ.get("ORCA_ENVIRONMENT") or "local").strip().lower()
    allowed = (_x.get("allow_production", "").lower() in _TRUE) or (
        os.environ.get("ORCA_MIGRATIONS_ALLOW_PRODUCTION", "").strip().lower() in _TRUE
    )
    if env == "production" and not allowed:
        raise SystemExit(
            "Refusing to run migrations with ORCA_ENVIRONMENT=production. Re-run with "
            "'-x allow_production=true' (or ORCA_MIGRATIONS_ALLOW_PRODUCTION=true) after review."
        )


def _url() -> str:
    raw = (
        _x.get("db_url")
        or os.environ.get("ORCA_MIGRATIONS_DATABASE_URL")
        or os.environ.get("ORCA_DATABASE_URL")
    )
    if not raw:
        raise SystemExit("No database URL: set ORCA_DATABASE_URL or pass -x db_url=...")
    url = make_url(raw)
    if url.drivername in ("postgresql", "postgres", "postgresql+psycopg2"):
        url = url.set(drivername="postgresql+asyncpg")
    return url.render_as_string(hide_password=False)


def _configure(connection: Connection | None, schema: str, **kw: Any) -> None:
    def include_name(name: str | None, type_: str, parent_names: Any) -> bool:
        if type_ == "schema":
            return name == schema
        return True

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=schema,
        include_schemas=True,
        include_name=include_name,
        compare_type=True,
        compare_server_default=False,
        **kw,
    )


def run_migrations_offline() -> None:
    """``alembic upgrade head --sql``: emit SQL for review (default schema names)."""
    _guard_production()
    schema = _schema()
    context.configure(
        url=_x.get("db_url") or "postgresql://",
        target_metadata=target_metadata,
        version_table_schema=schema,
        include_schemas=True,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        context.run_migrations()


def _do_run(connection: Connection, schema: str) -> None:
    exists = connection.execute(
        text("SELECT 1 FROM pg_namespace WHERE nspname = :s"), {"s": schema}
    ).first()
    if exists is None:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    connection.commit()
    if schema != SCHEMA:
        connection = connection.execution_options(schema_translate_map={SCHEMA: schema})
    _configure(connection, schema)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    _guard_production()
    schema = _schema()
    engine = create_async_engine(_url(), poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_do_run, schema)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    # Programmatic callers (tests) may pass an existing sync connection.
    conn = config.attributes.get("connection")
    if conn is not None:
        _guard_production()
        _do_run(conn, _schema())
    else:
        asyncio.run(run_migrations_online())
