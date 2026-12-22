"""SQLAlchemy implementation of the ``UnitOfWork`` port (Agent 3).

One ``AsyncSession`` per ``async with`` block; all repositories share it. Nothing is committed
implicitly: callers must ``await uow.commit()``. Leaving the block with an exception -- or
without committing -- rolls the transaction back. ORM objects returned inside the block stay
readable afterwards (sessions use ``expire_on_commit=False`` and objects are detached on exit),
but they are detached snapshots: lazy relationships cannot be loaded from them.
``commit()`` may be called several times in one block (each call ends the current
transaction; the next statement starts a new one).

DB-level races are mapped to ``ConcurrencyConflict`` (retryable): optimistic-lock failures
(``StaleDataError``), serialization failures (SQLSTATE 40001) and deadlocks (40P01).
"""

from __future__ import annotations

from typing import Self

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import ConcurrencyConflict
from app.database.repositories import (
    RepositoryOptions,
    SqlAlchemyAuditRepository,
    SqlAlchemyDeliveryRepository,
    SqlAlchemyJobRepository,
    SqlAlchemyMeetingRepository,
    SqlAlchemyPhoneSessionRepository,
    SqlAlchemySubscriptionRepository,
    SqlAlchemySummaryRepository,
    SqlAlchemyTranscriptRepository,
)
from app.domain.ports import (
    AuditRepository,
    Clock,
    DeliveryRepository,
    JobRepository,
    MeetingRepository,
    PhoneSessionRepository,
    SubscriptionRepository,
    SummaryRepository,
    TranscriptRepository,
)

_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})  # serialization, deadlock, lock


def sqlstate_of(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if isinstance(code, str):
            return code
    return None


def is_retryable_db_error(exc: BaseException) -> bool:
    return isinstance(exc, DBAPIError) and sqlstate_of(exc) in _RETRYABLE_SQLSTATES


class SqlAlchemyUnitOfWork:
    meetings: MeetingRepository
    jobs: JobRepository
    transcripts: TranscriptRepository
    summaries: SummaryRepository
    deliveries: DeliveryRepository
    subscriptions: SubscriptionRepository
    audit: AuditRepository
    phone_sessions: PhoneSessionRepository

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock,
        options: RepositoryOptions | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.clock = clock
        self.options = options or RepositoryOptions()
        self._session: AsyncSession | None = None

    @property
    def session(self) -> AsyncSession:
        """The active session (for Agent-3 helpers such as retention). Outside ``async with``
        this raises RuntimeError."""
        if self._session is None:
            raise RuntimeError("UnitOfWork used outside of 'async with'")
        return self._session

    async def __aenter__(self) -> Self:
        if self._session is not None:
            raise RuntimeError("UnitOfWork is not re-entrant; create a new one per block")
        session = self._session_factory()
        self._session = session
        self.meeting_repo = SqlAlchemyMeetingRepository(session, self.clock)
        self.job_repo = SqlAlchemyJobRepository(
            session, self.clock, default_max_attempts=self.options.job_max_attempts
        )
        self.transcript_repo = SqlAlchemyTranscriptRepository(
            session,
            self.clock,
            persistence=self.options.transcript_persistence,
            retention_days=self.options.transcript_retention_days,
        )
        self.summary_repo = SqlAlchemySummaryRepository(session, self.clock)
        self.delivery_repo = SqlAlchemyDeliveryRepository(session, self.clock)
        self.subscription_repo = SqlAlchemySubscriptionRepository(session, self.clock)
        self.audit_repo = SqlAlchemyAuditRepository(session, self.clock)
        self.phone_session_repo = SqlAlchemyPhoneSessionRepository(session, self.clock)
        self.meetings = self.meeting_repo
        self.jobs = self.job_repo
        self.transcripts = self.transcript_repo
        self.summaries = self.summary_repo
        self.deliveries = self.delivery_repo
        self.subscriptions = self.subscription_repo
        self.audit = self.audit_repo
        self.phone_sessions = self.phone_session_repo
        return self

    async def __aexit__(self, *exc: object) -> None:
        session = self._session
        if session is None:
            return
        try:
            # Exception or no explicit commit => discard pending DB work. Objects are detached
            # first so that values already loaded stay readable after the block (a rollback
            # would otherwise expire them and any later attribute access would fail).
            session.expunge_all()
            await session.rollback()
        finally:
            await session.close()
            self._session = None

    async def commit(self) -> None:
        try:
            await self.session.commit()
        except StaleDataError as exc:
            await self.session.rollback()
            raise ConcurrencyConflict("Concurrent modification detected at commit") from exc
        except DBAPIError as exc:
            if is_retryable_db_error(exc):
                await self.session.rollback()
                raise ConcurrencyConflict("Transaction conflict at commit (retryable)") from exc
            raise

    async def rollback(self) -> None:
        await self.session.rollback()

    async def flush(self) -> None:
        """Flush pending ORM changes, mapping optimistic-lock failures to ConcurrencyConflict."""
        try:
            await self.session.flush()
        except StaleDataError as exc:
            raise ConcurrencyConflict("Concurrent modification detected") from exc
