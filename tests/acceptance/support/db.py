# ruff: noqa: S608  -- table/schema names are constants; all values are bound parameters
"""Direct (synchronous, psycopg2) access to the acceptance database for setup + assertions.

Database: ``orca_test_a8`` on the local cluster. The schema is (re)created from
``app.database.models.Base.metadata`` once per session and truncated before every test.
Assertions read tables directly — the DB schema is a public contract (ARCHITECTURE §6).
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ASYNC_URL = os.environ.get(
    "ORCA_A8_DATABASE_URL", "postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a8")
SYNC_URL = ASYNC_URL.replace("+asyncpg", "+psycopg2")
SCHEMA = "orca_ai"


class Db:
    def __init__(self, url: str = SYNC_URL) -> None:
        self.engine: Engine = create_engine(url, future=True, pool_pre_ping=True)

    # ---------------------------------------------------------------- lifecycle ---------
    def lock_session(self) -> None:
        """Serialize acceptance runs that share orca_test_a8 (e.g. a full ``pytest tests``
        started while another acceptance run is active): hold a session advisory lock."""
        self._lock_conn = self.engine.connect()
        self._lock_conn.execute(text("SELECT pg_advisory_lock(80808080)"))
        self._lock_conn.commit()

    def reset_schema(self) -> None:
        from app.database.models import Base

        with self.engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        Base.metadata.create_all(self.engine)

    def truncate(self) -> None:
        from app.database.models import Base

        names = ", ".join(f"{SCHEMA}.{t.name}" for t in Base.metadata.sorted_tables)
        with self.engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))

    def dispose(self) -> None:
        lock = getattr(self, "_lock_conn", None)
        if lock is not None:
            lock.execute(text("SELECT pg_advisory_unlock(80808080)"))
            lock.close()
        self.engine.dispose()

    # ---------------------------------------------------------------- queries -----------
    def q(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            res = conn.execute(text(sql), params)
            return [dict(r._mapping) for r in res]

    def exec(self, sql: str, **params: Any) -> int:
        with self.engine.begin() as conn:
            return conn.execute(text(sql), params).rowcount

    def one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        rows = self.q(sql, **params)
        return rows[0] if rows else None

    def instances(self) -> list[dict[str, Any]]:
        return self.q(f"SELECT * FROM {SCHEMA}.meeting_instances ORDER BY start_time, id")

    def instance(self, calendar_event_id: str) -> dict[str, Any] | None:
        return self.one(f"SELECT * FROM {SCHEMA}.meeting_instances "
                        "WHERE calendar_event_id = :e", e=calendar_event_id)

    def instance_by_id(self, instance_id: Any) -> dict[str, Any] | None:
        return self.one(f"SELECT * FROM {SCHEMA}.meeting_instances WHERE id = :i",
                        i=instance_id)

    def jobs(self, job_type: str | None = None) -> list[dict[str, Any]]:
        if job_type:
            return self.q(f"SELECT * FROM {SCHEMA}.processing_jobs WHERE job_type = :t "
                          "ORDER BY created_at", t=job_type)
        return self.q(f"SELECT * FROM {SCHEMA}.processing_jobs ORDER BY created_at")

    def due_job_count(self, now: datetime) -> int:
        row = self.one(
            f"SELECT count(*) AS n FROM {SCHEMA}.processing_jobs WHERE "
            "(status IN ('PENDING','RETRY_SCHEDULED') AND run_after <= :now) OR "
            "(status = 'RUNNING' AND locked_until IS NOT NULL AND locked_until < :now)", now=now)
        return int(row["n"]) if row else 0

    def summaries(self, instance_id: Any | None = None) -> list[dict[str, Any]]:
        if instance_id is None:
            return self.q(f"SELECT * FROM {SCHEMA}.meeting_summaries ORDER BY created_at")
        return self.q(f"SELECT * FROM {SCHEMA}.meeting_summaries WHERE meeting_instance_id=:i "
                      "ORDER BY revision", i=instance_id)

    def action_items(self, instance_id: Any | None = None) -> list[dict[str, Any]]:
        if instance_id is None:
            return self.q(f"SELECT * FROM {SCHEMA}.action_items ORDER BY position")
        return self.q(f"SELECT * FROM {SCHEMA}.action_items WHERE meeting_instance_id=:i "
                      "ORDER BY position", i=instance_id)

    def deliveries(self, instance_id: Any | None = None) -> list[dict[str, Any]]:
        if instance_id is None:
            return self.q(f"SELECT * FROM {SCHEMA}.notification_deliveries ORDER BY created_at")
        return self.q(f"SELECT * FROM {SCHEMA}.notification_deliveries "
                      "WHERE meeting_instance_id=:i ORDER BY created_at", i=instance_id)

    def transcripts(self, instance_id: Any | None = None) -> list[dict[str, Any]]:
        if instance_id is None:
            return self.q(f"SELECT * FROM {SCHEMA}.meeting_transcripts")
        return self.q(f"SELECT * FROM {SCHEMA}.meeting_transcripts WHERE meeting_instance_id=:i",
                      i=instance_id)

    def audit(self, action: str | None = None) -> list[dict[str, Any]]:
        if action:
            return self.q(f"SELECT * FROM {SCHEMA}.audit_events WHERE action=:a ORDER BY id",
                          a=action)
        return self.q(f"SELECT * FROM {SCHEMA}.audit_events ORDER BY id")

    def subscriptions(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            return self.q(f"SELECT * FROM {SCHEMA}.workspace_subscriptions WHERE kind=:k", k=kind)
        return self.q(f"SELECT * FROM {SCHEMA}.workspace_subscriptions")

    def participants(self, instance_id: Any) -> list[dict[str, Any]]:
        return self.q(f"SELECT * FROM {SCHEMA}.meeting_participants "
                      "WHERE meeting_instance_id=:i", i=instance_id)

    def all_text(self) -> str:
        """Concatenated textual content of every row of every table (leak scans)."""
        from app.database.models import Base

        chunks: list[str] = []
        for t in Base.metadata.sorted_tables:
            for row in self.q(f"SELECT * FROM {SCHEMA}.{t.name}"):
                chunks.append(repr(row))
        return "\n".join(chunks)
