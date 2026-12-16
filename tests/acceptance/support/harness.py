"""Acceptance harness: real application (``create_app`` + ``build_container``) wired to the
simulated Google Workspace, a scripted AI provider, a FrozenClock and the a8 database.

Drives the system ONLY through public contracts:
* HTTP endpoints (ARCHITECTURE §7) via an in-process ASGI client,
* ``Container.run_due_jobs()`` (job runner drain),
* Google's REST APIs (simulated with respx at the HTTP layer),
* direct DB reads for assertions.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from ..simulator.push import (
    calendar_push_headers,
    conference_started_envelope,
    transcript_generated_envelope,
)
from ..simulator.workspace import GoogleWorkspaceSim, SimConference, SimEvent, SimTranscript
from .ai import ScriptedProvider
from .db import ASYNC_URL, Db
from .doubles import SIM_OIDC, SimSecretProvider
from .people import (
    ADMIN,
    ATTENDEE_1,
    ATTENDEE_2,
    ATTENDEE_3,
    HR_ORGANIZER,
    ORGANIZER,
    ORGANIZER_2,
)

BASE_URL = "https://orca-ai.test"
PUBSUB_SA = "pubsub-push@orca-ai-test.iam.gserviceaccount.com"
TASKS_SA = "tasks-invoker@orca-ai-test.iam.gserviceaccount.com"
SCHEDULER_SA = "scheduler@orca-ai-test.iam.gserviceaccount.com"


def require(module: str) -> Any:
    """Import an implementation module; skip ONLY if that module itself is missing."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing and (module == missing or module.startswith(missing + ".")):
            pytest.skip(f"implementation module {module} not present yet")
        raise


def make_settings(mode: str = "PILOT", **overrides: Any) -> Any:
    from app.core.config import Settings

    base: dict[str, Any] = {
        "environment": "test",
        "mode": mode,
        "database_url": ASYNC_URL,
        "public_base_url": BASE_URL,
        "push_auth_audience": BASE_URL,
        "gcp_project_id": "orca-ai-test",
        "google_oauth_client_id": "sim-oauth-client-id.test.invalid",
        "google_oauth_secret_name":
            "projects/orca-ai-test/secrets/orca-ai-bot-oauth/versions/latest",
        "calendar_channel_token_secret_name":
            "projects/orca-ai-test/secrets/orca-ai-calendar-channel-token/versions/latest",
        "workspace_events_topic": "projects/orca-ai-test/topics/orca-ai-workspace-events",
        "pubsub_push_service_account": PUBSUB_SA,
        "tasks_invoker_service_account": TASKS_SA,
        "scheduler_service_account": SCHEDULER_SA,
        "chat_app_service_account": "orca-chat-app@orca-ai-test.iam.gserviceaccount.com",
        "chat_app_project_number": "123456789012",
        "ai_provider": "mock",
        "log_json": False,
        "delivery_enabled": True,
        "chat_space_allowlist": [],
        "job_backoff_base_seconds": 30,
        "job_backoff_max_seconds": 600,
    }
    if mode == "PILOT":
        base["pilot_organizer_allowlist"] = [ORGANIZER, ORGANIZER_2, HR_ORGANIZER]
        base["pilot_recipient_allowlist"] = [ORGANIZER, ORGANIZER_2, HR_ORGANIZER, ATTENDEE_1,
                                             ATTENDEE_2, ATTENDEE_3, ADMIN]
    base.update(overrides)
    return Settings(_env_file=None, **base)


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @staticmethod
    def format(r: logging.LogRecord) -> str:
        try:
            msg = r.getMessage()
        except Exception:
            msg = str(r.msg)
        extras = {k: v for k, v in r.__dict__.items() if k not in _STD_ATTRS}
        exc = ""
        if r.exc_info:
            exc = logging.Formatter().formatException(r.exc_info)
        return f"{r.levelname} {r.name} {msg} {extras!r} {exc} {r.args!r}"

    def dump(self) -> str:
        return "\n".join(self.format(r) for r in self.records)

    def at_least(self, level: int) -> list[logging.LogRecord]:
        return [r for r in self.records if r.levelno >= level]


_STD_ATTRS = set(logging.LogRecord("x", 0, "x", 0, "x", None, None).__dict__) | {"message",
                                                                                   "asctime"}


class Harness:
    def __init__(self, *, settings: Any, clock: Any, sim: GoogleWorkspaceSim, db: Db,
                 provider: ScriptedProvider, verifier: Any, directory: Any,
                 secrets: SimSecretProvider, logs: LogCapture) -> None:
        self.settings = settings
        self.clock = clock
        self.sim = sim
        self.db = db
        self.ai = provider
        self.verifier = verifier
        self.directory = directory
        self.secrets = secrets
        self.logs = logs
        self.container: Any = None
        self.app: Any = None
        self.client: httpx.AsyncClient | None = None
        self._stack = contextlib.AsyncExitStack()
        self.message_numbers: dict[str, int] = {}
        self.chat_opt_in = False
        self.oidc_signer: Any = None  # set => internal/pubsub calls carry real signed tokens
        self.responses: list[httpx.Response] = []

    # ------------------------------------------------------------------ construction -----

    async def start(self, **overrides: Any) -> Harness:
        container_mod = require("app.container")
        main_mod = require("app.main")
        analyzer_mod = require("app.intelligence.analyzer")
        if "analyzer" not in overrides:
            overrides["analyzer"] = analyzer_mod.TranscriptAnalyzer(self.ai, self.settings,
                                                                    self.clock)
        overrides.setdefault("clock", self.clock)
        if self.verifier is not None:
            overrides.setdefault("request_verifier", self.verifier)
        if self.directory is not None:
            overrides.setdefault("directory", self.directory)
        overrides.setdefault("secrets", self.secrets)
        built = container_mod.build_container(self.settings, **overrides)
        if inspect.isawaitable(built):
            built = await built
        if self.chat_opt_in:
            built = self._with_chat_opt_in(container_mod, built, overrides)
        self.container = built
        self.app = main_mod.create_app(self.settings, self.container)
        lifespan = getattr(self.app.router, "lifespan_context", None)
        if lifespan is not None:
            await self._stack.enter_async_context(lifespan(self.app))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url=BASE_URL, timeout=60)
        await self._stack.enter_async_context(self.client)
        # app may (re)configure logging during startup: attach our handler afterwards
        root = logging.getLogger()
        if self.logs not in root.handlers:
            root.addHandler(self.logs)
        # ORCA_A8_LOG_LEVEL lets a developer bisect logging-related failures; default DEBUG
        # so every log statement in the code under test is exercised (and leak-scanned).
        root.setLevel(os.environ.get("ORCA_A8_LOG_LEVEL", "DEBUG"))
        return self

    def _with_chat_opt_in(self, container_mod: Any, c: Any, overrides: dict[str, Any]) -> Any:
        """Documented OPT-IN deployment config (A5): Chat space members resolved to e-mails
        via Admin SDK Directory (Chat API returns only users/{id}); Chat app identity token
        from the simulated token endpoint instead of ADC. Rebuilds the container through
        ``build_container`` overrides, reusing every other component."""
        notif_mod = require("app.notifications.factory")
        chat_mod = require("app.integrations.google_chat.sender")
        sim = self.sim

        class _ChatAppToken:
            async def get_access_token(self) -> str:
                return sim.issue_access_token("chat-app")

        bundle = notif_mod.build_notifications(
            self.settings, google_credentials=c.google_credentials, uow_factory=c.uow_factory,
            policy=c.policy, audit=c.audit, clock=c.clock, http=c.http,
            capabilities=c.capabilities, chat_app_credentials=_ChatAppToken(),
            member_email_resolver=chat_mod.DirectoryMemberEmailResolver(
                c.http, c.google_credentials))
        keep = {name: getattr(c, name) for name in (
            "uow_factory", "engine", "http", "secrets", "directory", "policy", "audit",
            "redactor", "request_verifier", "google_credentials", "calendar", "meet", "docs",
            "workspace_events", "transcripts", "mock_workspace", "analyzer", "dispatcher",
            "clock")}
        keep.update(email=bundle.email, chat=bundle.chat, distributor=bundle.distributor,
                    organizer_notifier=bundle.organizer_notifier)
        keep.update({k: v for k, v in overrides.items() if k not in keep})
        return container_mod.build_container(self.settings, **keep)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._stack.aclose()
        await close_container(self.container)
        logging.getLogger().removeHandler(self.logs)

    async def restart(self, **overrides: Any) -> Harness:
        """Simulate a Cloud Run instance restart: brand-new container + app, same DB/sim."""
        with contextlib.suppress(Exception):
            await self._stack.aclose()
        await close_container(self.container)
        self._stack = contextlib.AsyncExitStack()
        return await self.start(**overrides)

    # ------------------------------------------------------------------ job running ------

    async def drain(self, max_rounds: int = 40, container: Any = None) -> int:
        """Run due jobs until the queue is quiescent at the current (frozen) time."""
        c = container or self.container
        rounds = 0
        idle = 0
        while rounds < max_rounds:
            rounds += 1
            res = c.run_due_jobs()
            if inspect.isawaitable(res):
                res = await res
            due = self.db.due_job_count(self.clock.now())
            if due == 0:
                break
            if not res:
                idle += 1
                if idle >= 2:
                    break
        return rounds

    async def internal(self, path: str, json: Any = None, *, auth: str | None = SIM_OIDC
                       ) -> httpx.Response:
        assert self.client is not None
        if auth == SIM_OIDC and self.oidc_signer is not None:
            caller = TASKS_SA if path.startswith("/internal/tasks") else SCHEDULER_SA
            auth = "Bearer " + self.oidc_signer.mint(audience=self.settings.push_auth_audience,
                                                     email=caller, issued_at=self.clock.now())
        headers = {"Authorization": auth} if auth else {}
        r = await self.client.post(path, json=json if json is not None else {}, headers=headers)
        self.responses.append(r)
        return r

    async def reconcile(self) -> httpx.Response:
        r = await self.internal("/internal/scheduler/reconcile")
        assert r.status_code < 300, f"reconcile failed: {r.status_code} {r.text}"
        await self.drain()
        return r

    async def advance(self, **delta: float) -> None:
        """Move the frozen clock forward and run the scheduled reconciliation."""
        self.clock.advance(**delta)
        await self.reconcile()

    async def advance_to(self, when: datetime, step_minutes: int | None = None) -> None:
        if step_minutes:
            while self.clock.now() + timedelta(minutes=step_minutes) < when:
                await self.advance(minutes=step_minutes)
        if when > self.clock.now():
            self.clock.set(when)
        await self.reconcile()

    # ------------------------------------------------------------------ calendar ---------

    def active_channel(self) -> dict[str, Any] | None:
        chans = [c for c in self.sim.watch_channels.values() if c["active"]]
        return chans[-1] if chans else None

    async def ensure_watch(self) -> dict[str, Any] | None:
        if self.active_channel() is None:
            r = await self.internal("/internal/scheduler/renew-subscriptions")
            assert r.status_code < 300, f"renew-subscriptions failed: {r.status_code} {r.text}"
            await self.drain()
        return self.active_channel()

    async def calendar_push(self, *, state: str = "exists", message_number: int | None = None,
                            channel: dict[str, Any] | None = None, token: str | None = None,
                            omit_token: bool = False, drain: bool = True) -> httpx.Response:
        assert self.client is not None
        ch = channel or self.active_channel()
        assert ch is not None, "no Calendar watch channel registered by the app (events.watch)"
        if message_number is None:
            message_number = self.message_numbers.get(ch["id"], 0) + 1
        self.message_numbers[ch["id"]] = max(self.message_numbers.get(ch["id"], 0),
                                             message_number)
        headers = calendar_push_headers(ch, state=state, message_number=message_number,
                                        token=token, omit_token=omit_token)
        r = await self.client.post("/webhooks/calendar", headers=headers, content=b"")
        self.responses.append(r)
        if drain:
            await self.drain()
        return r

    async def sync_calendar(self) -> None:
        """Make the app notice calendar changes (push notification; else scheduled sync)."""
        ch = await self.ensure_watch()
        if ch is not None:
            if self.message_numbers.get(ch["id"]) is None:
                r = await self.calendar_push(state="sync", message_number=1)
                assert r.status_code < 300, f"calendar sync push rejected: {r.status_code}"
            r = await self.calendar_push(state="exists")
            assert r.status_code < 300, f"calendar push rejected: {r.status_code} {r.text}"
        else:
            await self.reconcile()

    # ------------------------------------------------------------------ meet events ------

    def subscription_for(self, space_name: str) -> str:
        target = f"//meet.googleapis.com/{space_name}"
        for s in self.sim.subscriptions.values():
            if s["targetResource"] == target and s["state"] == "ACTIVE":
                return s["name"]
        return "subscriptions/simsub-unknown"

    async def deliver_meet_event(self, envelope: dict[str, Any], *, auth: str | None = SIM_OIDC,
                                 drain: bool = True) -> httpx.Response:
        assert self.client is not None
        if auth == SIM_OIDC and self.oidc_signer is not None:
            auth = "Bearer " + self.oidc_signer.mint(audience=self.settings.push_auth_audience,
                                                     email=PUBSUB_SA, issued_at=self.clock.now())
        headers = {"Authorization": auth} if auth else {}
        r = await self.client.post("/webhooks/workspace-events", json=envelope, headers=headers)
        self.responses.append(r)
        if drain:
            await self.drain()
        return r

    async def conference_started(self, ev: SimEvent, *, at: datetime | None = None,
                                 ce_id: str | None = None) -> SimConference:
        conf = self.sim.start_conference(ev, at=at or self.clock.now())
        env = conference_started_envelope(conf, subscription_name=self.subscription_for(
            conf.space.name), ce_id=ce_id, ce_time=conf.start)
        r = await self.deliver_meet_event(env)
        assert r.status_code < 300, f"conference.started push rejected: {r.status_code} {r.text}"
        return conf

    def transcript_envelope(self, conf: SimConference, tr: SimTranscript,
                            ce_id: str | None = None) -> dict[str, Any]:
        return transcript_generated_envelope(
            conf, tr, subscription_name=self.subscription_for(conf.space.name), ce_id=ce_id,
            ce_time=self.clock.now())

    async def transcript_generated(self, conf: SimConference, tr: SimTranscript, *,
                                   ce_id: str | None = None, drain: bool = True
                                   ) -> httpx.Response:
        r = await self.deliver_meet_event(self.transcript_envelope(conf, tr, ce_id), drain=drain)
        assert r.status_code < 300, f"fileGenerated push rejected: {r.status_code} {r.text}"
        return r

    async def run_meeting(self, ev: SimEvent, lines: list[tuple[str, str]], *,
                          deliver_event: bool = True, transcript_delay_minutes: int = 10,
                          with_doc: bool = True) -> tuple[SimConference, SimTranscript]:
        """Meeting happens at its scheduled time; transcript generated after it ends."""
        if self.clock.now() < ev.start:
            self.clock.set(ev.start + timedelta(minutes=1))
        conf = await self.conference_started(ev, at=self.clock.now())
        self.clock.set(ev.end)
        self.sim.end_conference(conf, at=ev.end)
        await self.advance(minutes=5)  # reconcile after scheduled end
        self.clock.advance(minutes=transcript_delay_minutes)
        tr = self.sim.add_transcript(conf, lines, with_doc=with_doc)
        if deliver_event:
            await self.transcript_generated(conf, tr)
        return conf, tr

    # ------------------------------------------------------------------ API -------------

    def principal_headers(self, email: str, roles: list[str] | None = None) -> dict[str, str]:
        v = email if not roles else f"{email};{','.join(roles)}"
        return {"X-Orca-Debug-User": v}

    async def api(self, method: str, path: str, *, user: str | None,
                  roles: list[str] | None = None, json: Any = None) -> httpx.Response:
        assert self.client is not None
        headers = self.principal_headers(user, roles) if user else {}
        r = await self.client.request(method, path, headers=headers, json=json)
        self.responses.append(r)
        return r

    async def approve(self, instance_id: Any, *, user: str = ORGANIZER,
                      roles: list[str] | None = None, drain: bool = True) -> httpx.Response:
        r = await self.api("POST", f"/api/v1/meetings/{instance_id}/summary/approve", user=user,
                           roles=roles, json={})
        if drain:
            await self.drain()
        return r

    # ------------------------------------------------------------------ DB shortcuts -----

    def inst(self, ev: SimEvent | str) -> dict[str, Any]:
        eid = ev if isinstance(ev, str) else ev.id
        row = self.db.instance(eid)
        assert row is not None, f"no meeting_instances row for calendar event {eid}"
        return row

    def state(self, ev: SimEvent | str) -> str:
        return str(self.inst(ev)["state"])

    def gmail_sends(self) -> int:
        return len(self.sim.sent_emails)

    def chat_posts(self) -> int:
        return len(self.sim.chat_posts)


async def close_container(container: Any) -> None:
    if container is None:
        return
    for attr in ("aclose", "close", "shutdown", "dispose"):
        fn = getattr(container, attr, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                res = fn()
                if inspect.isawaitable(res):
                    await res
            return
    engine = getattr(container, "engine", None)
    if engine is not None:
        with contextlib.suppress(Exception):
            await engine.dispose()


def clock_start() -> datetime:
    now = datetime.now(UTC)
    return now.replace(second=0, microsecond=0)


def new_uuid() -> str:
    return str(uuid.uuid4())
