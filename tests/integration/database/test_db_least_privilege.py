"""migrations/sql/least_privilege.sql: runtime role gets DML only, no DDL.

Creates two throwaway cluster roles (orca_test_a3_lp_*) and a throwaway database, runs the
script with psql, migrates as the migrator role, then probes the runtime role. Skipped when
``psql`` is not installed.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator

import pytest
from a3_db_helpers import A3_URL, ROOT, run_alembic, sync_url
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

pytestmark = pytest.mark.integration
DB = "orca_test_a3_lp"
MIGRATOR = "orca_test_a3_lp_migrator"
RUNTIME = "orca_test_a3_lp_runtime"


def _with(user: str | None = None, db: str | None = None) -> str:
    u = make_url(A3_URL)
    if user:
        u = u.set(username=user)
    if db:
        u = u.set(database=db)
    return u.render_as_string(hide_password=False)


@pytest.fixture
def lp_db(migrated_db: str) -> Iterator[None]:
    if shutil.which("psql") is None:
        pytest.skip("psql not installed")
    admin = create_engine(sync_url(A3_URL, "postgres"), isolation_level="AUTOCOMMIT")

    def cleanup() -> None:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
            for role in (MIGRATOR, RUNTIME):
                conn.execute(text(f"DROP ROLE IF EXISTS {role}"))

    cleanup()
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {DB}"))
    try:
        yield
    finally:
        cleanup()
        admin.dispose()


def _psql_script() -> None:
    u = make_url(A3_URL)
    cmd = [
        "psql", "-X", "-q", "-h", str(u.host), "-p", str(u.port or 5432), "-U", str(u.username),
        "-d", DB, "-v", "schema=orca_ai", "-v", f"migrator={MIGRATOR}",
        "-v", f"runtime={RUNTIME}", "-f", str(ROOT / "migrations/sql/least_privilege.sql"),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)  # noqa: S603


def test_runtime_role_is_dml_only(lp_db):
    _psql_script()
    admin = create_engine(sync_url(_with(db=DB)), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"ALTER ROLE {MIGRATOR} LOGIN"))
        conn.execute(text(f"ALTER ROLE {RUNTIME} LOGIN"))
    admin.dispose()
    run_alembic(_with(user=MIGRATOR, db=DB), "upgrade", "head")
    _psql_script()  # idempotent re-run (grants on now-existing tables)

    rt = create_engine(sync_url(_with(user=RUNTIME, db=DB)))
    try:
        with rt.connect() as conn:
            conn.execute(text(
                "INSERT INTO audit_events (action, actor, details) "
                "VALUES ('DATA_DELETED', 'lp-test', '{}')"))  # search_path = orca_ai
            assert conn.execute(text("SELECT count(*) FROM orca_ai.audit_events")).scalar() == 1
            conn.execute(text("DELETE FROM orca_ai.audit_events"))
            conn.commit()
        forbidden = [
            "CREATE TABLE orca_ai.evil (i int)",
            "CREATE TABLE public.evil (i int)",
            "ALTER TABLE orca_ai.meetings ADD COLUMN evil int",
            "DROP TABLE orca_ai.audit_events",
            "UPDATE orca_ai.alembic_version SET version_num = 'x'",
            "CREATE SCHEMA evil",
        ]
        for sql in forbidden:
            with rt.connect() as conn, pytest.raises(ProgrammingError):
                conn.execute(text(sql))
    finally:
        rt.dispose()
