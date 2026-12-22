"""Dependency-injection container (ARCHITECTURE §8).

``build_container`` calls each area's single factory in the documented order
(A3 database → A6 security → A2 workspace → A4 AI → A5 notifications). MOCK-vs-real
selection happens *inside* each factory. Any attribute can be overridden by keyword; when every
attribute a factory would provide is overridden, that factory is not called at all (so unit
tests can build a container entirely from fakes).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any
from uuid import UUID

import httpx

from app.core.clock import SystemClock
from app.core.config import Settings
from app.domain.enums import Environment
from app.domain.modes import Capabilities, capabilities_for
from app.domain.ports import (
    AuditLogger,
    CalendarClient,
    ChatSender,
    Clock,
    Directory,
    DocsClient,
    EmailSender,
    GoogleCredentialsProvider,
    MeetClient,
    MeetingAnalyzer,
    MeetingPolicy,
    OrganizerNotifier,
    Redactor,
    RequestVerifier,
    SecretProvider,
    SpeechTranscriber,
    SummaryDistributor,
    TaskDispatcher,
    TelephonyClient,
    TranscriptService,
    UnitOfWorkFactory,
    WorkspaceEventsClient,
)
from app.integrations.telephony.factory import DisabledSpeech, DisabledTelephony
from app.workers.dispatchers import CloudTasksDispatcher, InlineDispatcher
from app.workers.runner import JobOutcome, JobRunner, make_worker_id

logger = logging.getLogger(__name__)

__all__ = [
    "CloudTasksDispatcher",
    "Container",
    "InlineDispatcher",
    "build_container",
]


@dataclass
class Container:
    settings: Settings
    clock: Clock
    capabilities: Capabilities
    uow_factory: UnitOfWorkFactory
    secrets: SecretProvider
    google_credentials: GoogleCredentialsProvider
    calendar: CalendarClient
    meet: MeetClient
    docs: DocsClient
    workspace_events: WorkspaceEventsClient
    transcripts: TranscriptService
    analyzer: MeetingAnalyzer
    email: EmailSender
    chat: ChatSender
    distributor: SummaryDistributor
    directory: Directory
    policy: MeetingPolicy
    audit: AuditLogger
    redactor: Redactor
    dispatcher: TaskDispatcher
    request_verifier: RequestVerifier
    organizer_notifier: OrganizerNotifier
    # Phone dial-in transcription (safe default: disabled; MOCK uses in-memory fakes).
    telephony: TelephonyClient = field(default_factory=DisabledTelephony)
    speech: SpeechTranscriber = field(default_factory=DisabledSpeech)
    http: httpx.AsyncClient | None = None
    engine: Any | None = None  # sqlalchemy AsyncEngine (None with fake UoW factories)
    mock_workspace: Any | None = None  # A2 MockWorkspace in MOCK mode
    worker_id: str = field(default_factory=make_worker_id)
    _runner: JobRunner | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        bind = getattr(self.dispatcher, "bind_runner", None)
        if callable(bind):
            bind(self.run_job)

    # -- jobs ---------------------------------------------------------------------------------
    @property
    def runner(self) -> JobRunner:
        if self._runner is None:
            from app.meetings.registry import default_registry

            self._runner = JobRunner(self, default_registry(), worker_id=self.worker_id)
        return self._runner

    def set_runner(self, runner: JobRunner) -> None:
        self._runner = runner

    async def run_job(self, job_id: UUID) -> JobOutcome:
        return await self.runner.run(job_id)

    async def run_due_jobs(self, max_iterations: int = 100) -> int:
        """Synchronously drain due jobs (tests / local dev). Returns the number of job runs
        attempted. Stops when nothing is due, when a full pass makes no progress, or after
        ``max_iterations`` runs (protects against retry loops)."""
        runs = 0
        while runs < max_iterations:
            async with self.uow_factory() as uow:
                due = [j.id for j in await uow.jobs.list_due(limit=50)]
            if not due:
                break
            progressed = False
            for job_id in due:
                if runs >= max_iterations:
                    break
                outcome = await self.run_job(job_id)
                runs += 1
                progressed = progressed or outcome != JobOutcome.NOT_CLAIMED
            if not progressed:
                break
        return runs

    # -- lifecycle ----------------------------------------------------------------------------
    async def aclose(self) -> None:
        aclose_dispatcher = getattr(self.dispatcher, "aclose", None)
        if callable(aclose_dispatcher):
            try:
                await aclose_dispatcher()
            except Exception as exc:
                logger.warning("dispatcher close failed", extra={"error_type": type(exc).__name__})
        if self.http is not None:
            await self.http.aclose()
        if self.engine is not None:
            dispose = getattr(self.engine, "dispose", None)
            if callable(dispose):
                await dispose()


_INIT_FIELDS = frozenset(f.name for f in fields(Container) if f.init)


def _bundle(overrides: Mapping[str, Any], mapping: Mapping[str, str],
            factory: Callable[[], Any]) -> dict[str, Any]:
    """mapping: container attribute -> bundle attribute. Calls ``factory`` only if at least
    one attribute is not overridden."""
    if all(name in overrides for name in mapping):
        return {name: overrides[name] for name in mapping}
    bundle = factory()
    return {name: overrides[name] if name in overrides else getattr(bundle, attr)
            for name, attr in mapping.items()}


def default_dispatcher(settings: Settings, clock: Clock) -> TaskDispatcher:
    if settings.environment in (Environment.LOCAL, Environment.TEST):
        return InlineDispatcher(auto_run=settings.environment == Environment.LOCAL)
    return CloudTasksDispatcher(settings, clock=clock)


def build_container(settings: Settings, **overrides: Any) -> Container:
    unknown = set(overrides) - _INIT_FIELDS
    if unknown:
        raise TypeError(f"unknown container overrides: {sorted(unknown)}")

    clock: Clock = overrides.get("clock") or SystemClock()
    caps: Capabilities = overrides.get("capabilities") or capabilities_for(settings.mode)
    http: httpx.AsyncClient = overrides.get("http") or httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False)

    # A3 — database
    if "uow_factory" in overrides:
        uow_factory = overrides["uow_factory"]
        engine = overrides.get("engine")
    else:
        from app.database.session import create_uow_factory

        engine, uow_factory = create_uow_factory(settings, clock=clock)
        engine = overrides.get("engine", engine)

    # A6 — security
    def _security() -> Any:
        import inspect

        from app.security.factory import build_security

        kwargs: dict[str, Any] = {"uow_factory": uow_factory, "clock": clock, "http": http}
        # A directory override must reach the policy/auth built inside the bundle (F6).
        if "directory" in overrides and "directory" in inspect.signature(
                build_security).parameters:
            kwargs["directory"] = overrides["directory"]
        return build_security(settings, **kwargs)

    sec = _bundle(overrides, {n: n for n in ("secrets", "directory", "policy", "audit",
                                             "redactor", "request_verifier")}, _security)

    # A2 — Google Workspace
    def _workspace() -> Any:
        from app.integrations.factory import build_workspace

        return build_workspace(settings, secrets=sec["secrets"], clock=clock, http=http)

    ws = _bundle(overrides, {"google_credentials": "credentials", "calendar": "calendar",
                             "meet": "meet", "docs": "docs",
                             "workspace_events": "workspace_events",
                             "transcripts": "transcripts", "mock_workspace": "mock"},
                 _workspace)

    # Phone dial-in (Twilio + Speech-to-Text)
    def _telephony() -> Any:
        from app.integrations.telephony.factory import build_telephony

        return build_telephony(settings, secrets=sec["secrets"], clock=clock, http=http)

    phone = _bundle(overrides, {"telephony": "telephony", "speech": "speech"}, _telephony)
    if "transcripts" not in overrides:
        from app.integrations.telephony.transcripts import PhoneAwareTranscriptService

        ws["transcripts"] = PhoneAwareTranscriptService(ws["transcripts"], phone["speech"])

    # A4 — AI
    if "analyzer" in overrides:
        analyzer = overrides["analyzer"]
    else:
        from app.intelligence.factory import build_analyzer

        analyzer = build_analyzer(settings, secrets=sec["secrets"], clock=clock, http=http)

    # A5 — notifications
    def _notifications() -> Any:
        from app.notifications.factory import build_notifications

        return build_notifications(
            settings, google_credentials=ws["google_credentials"], uow_factory=uow_factory,
            policy=sec["policy"], audit=sec["audit"], clock=clock, http=http,
            capabilities=caps,
        )

    notif = _bundle(overrides, {n: n for n in ("email", "chat", "distributor",
                                               "organizer_notifier")}, _notifications)

    dispatcher = overrides.get("dispatcher") or default_dispatcher(settings, clock)

    kwargs: dict[str, Any] = {
        "settings": settings, "clock": clock, "capabilities": caps,
        "uow_factory": uow_factory, "engine": engine, "http": http,
        "analyzer": analyzer, "dispatcher": dispatcher,
        **sec, **ws, **notif, **phone,
    }
    if "worker_id" in overrides:
        kwargs["worker_id"] = overrides["worker_id"]
    return Container(**kwargs)
