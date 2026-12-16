"""Shared repository plumbing (Agent 3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import ConcurrencyConflict
from app.domain.enums import TranscriptPersistence
from app.domain.ports import Clock

# Repositories mix ORM reads with Core UPDATE ... RETURNING (synchronize_session=False), so every
# ORM read refreshes identity-map objects instead of returning stale in-memory state.
FRESH: dict[str, Any] = {"populate_existing": True}


@dataclass(frozen=True, slots=True)
class RepositoryOptions:
    """Settings-derived knobs repositories need (kept small so repos don't depend on Settings)."""

    transcript_persistence: TranscriptPersistence = TranscriptPersistence.REFERENCE_ONLY
    transcript_retention_days: int = 7
    job_max_attempts: int = 6


def clip(value: str | None, length: int) -> str | None:
    """Truncate free text to a column length (errors, reasons). Never used on identifiers."""
    if value is None:
        return None
    return value if len(value) <= length else value[: length - 1] + "…"


def lower_or_none(value: str | None) -> str | None:
    return value.strip().lower() if value else None


class SqlAlchemyRepository:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self.session = session
        self.clock = clock

    def now(self) -> datetime:
        return self.clock.now()

    async def _flush(self) -> None:
        try:
            await self.session.flush()
        except StaleDataError as exc:
            raise ConcurrencyConflict("Concurrent modification detected") from exc
