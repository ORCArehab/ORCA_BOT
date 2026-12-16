"""Shared helpers for Agent 3 integration tests (synthetic data only)."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.database.models import MeetingInstance
from app.database.session import SqlAlchemyUnitOfWorkFactory
from app.domain.enums import Certainty, Sensitivity
from app.domain.models import (
    ActionItem,
    AnalysisResult,
    Decision,
    MeetingAnalysis,
    TokenUsage,
    TranscriptCitation,
)
from tests.fixtures.synthetic import BOT_EMAIL, ORG_DOMAIN, load_calendar_events

EVENTS = load_calendar_events()
ROOT = Path(__file__).resolve().parents[3]
# Precedence: ORCA_A3_TEST_DATABASE_URL > TEST_DATABASE_URL > local orca_test_a3.
A3_URL = (
    os.environ.get("ORCA_A3_TEST_DATABASE_URL")
    or os.environ.get("TEST_DATABASE_URL")
    or "postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a3"
)


def sync_url(url: str, database: str | None = None) -> str:
    u = make_url(url).set(drivername="postgresql+psycopg2")
    if database is not None:
        u = u.set(database=database)
    return u.render_as_string(hide_password=False)


def alembic_config(url: str, schema: str = "orca_ai") -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.cmd_opts = None
    cfg.attributes["schema"] = schema
    return cfg


def run_alembic(url: str, action: str, target: str, *, schema: str = "orca_ai") -> None:
    """Run alembic upgrade/downgrade over a sync psycopg2 connection (env.py honours
    ``config.attributes['connection']``)."""
    engine = create_engine(sync_url(url))
    try:
        with engine.connect() as conn:
            cfg = alembic_config(url, schema)
            cfg.attributes["connection"] = conn
            os.environ["ORCA_DATABASE_SCHEMA"] = schema
            try:
                getattr(command, action)(cfg, target)
            finally:
                os.environ.pop("ORCA_DATABASE_SCHEMA", None)
            conn.commit()
    finally:
        engine.dispose()




async def upsert(uow_factory: SqlAlchemyUnitOfWorkFactory, key: str = "single",
                 sensitivity: Sensitivity = Sensitivity.STANDARD
                 ) -> tuple[MeetingInstance, bool]:
    async with uow_factory() as uow:
        inst, created = await uow.meetings.upsert_from_event(
            EVENTS[key], sensitivity=sensitivity, internal_domains={ORG_DOMAIN},
            bot_email=BOT_EMAIL,
        )
        await uow.commit()
    return inst, created


def analysis_result(*, decisions: int = 2, actions: int = 2) -> AnalysisResult:
    cite = (TranscriptCitation(segment_refs=("T0003", "T0004")),
            TranscriptCitation(segment_refs=("T0004",)))
    return AnalysisResult(
        analysis=MeetingAnalysis(
            meeting_title="Q1 Planning Sync",
            executive_summary="Synthetic summary of a fictional planning meeting.",
            decisions=tuple(
                Decision(description=f"Synthetic decision {i}", citations=cite)
                for i in range(decisions)
            ),
            action_items=tuple(
                ActionItem(
                    description=f"Synthetic action {i}",
                    assignee_name="Jordan Lee",
                    assignee_email="Jordan.Lee@orcarehab.com",
                    due_date=date(2026, 12, 11),
                    assignment_certainty=Certainty.EXPLICIT,
                    citations=cite,
                )
                for i in range(actions)
            ),
        ),
        provider="mock",
        model="mock-deterministic-v1",
        prompt_version="v1",
        usage=TokenUsage(input_tokens=1200, output_tokens=300, estimated_cost_usd=0.0123),
        warnings=("synthetic warning",),
    )
