"""UnitOfWork semantics + engine helpers."""

from __future__ import annotations

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.core.config import Settings
from app.database.models import ProcessingJob
from app.database.session import check_database, create_uow_factory
from app.database.uow import SqlAlchemyUnitOfWork
from app.domain.enums import JobType
from app.domain.ports import UnitOfWork

pytestmark = pytest.mark.integration


async def _jobs(uow_factory) -> int:
    async with uow_factory() as uow:
        return (await uow.session.execute(
            select(func.count()).select_from(ProcessingJob))).scalar_one()


async def test_commit_persists_and_objects_stay_readable(uow_factory):
    async with uow_factory() as uow:
        assert isinstance(uow, SqlAlchemyUnitOfWork)
        job, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-commit")
        await uow.commit()
    assert job.idempotency_key == "k-commit"  # readable after the block
    assert await _jobs(uow_factory) == 1


async def test_no_commit_means_rollback(uow_factory):
    async with uow_factory() as uow:
        job, _ = await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-nocommit")
    assert job.status is not None  # snapshot still readable
    assert await _jobs(uow_factory) == 0


async def test_exception_rolls_back(uow_factory):
    async def body() -> None:
        async with uow_factory() as uow:
            await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-exc")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await body()
    assert await _jobs(uow_factory) == 0


async def test_explicit_rollback_and_multiple_commits(uow_factory):
    async with uow_factory() as uow:
        await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-a")
        await uow.commit()
        await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-b")
        await uow.rollback()
        await uow.jobs.enqueue(JobType.CALENDAR_SYNC, "k-c")
        await uow.commit()
    assert await _jobs(uow_factory) == 2


async def test_not_reentrant_and_outside_use(uow_factory):
    uow = uow_factory()
    with pytest.raises(RuntimeError):
        _ = uow.session
    async with uow:
        with pytest.raises(RuntimeError):
            await uow.__aenter__()


def test_factory_satisfies_protocol(uow_factory):
    uow: UnitOfWork = uow_factory()
    assert isinstance(uow, SqlAlchemyUnitOfWork)


async def test_check_database(engine_and_factory):
    engine, _ = engine_and_factory
    assert await check_database(engine) is True
    bad_engine, _ = create_uow_factory(
        Settings(database_url=SecretStr("postgresql+asyncpg://nobody@127.0.0.1:1/none")))
    try:
        assert await check_database(bad_engine) is False
    finally:
        await bad_engine.dispose()
