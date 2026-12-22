# ORCA AI — Architecture & Shared Contracts

> **Status:** Phase 1 (meeting intelligence). This document is the single source of truth
> that all development agents reference. Contract changes go through the lead orchestrator.

## 1. Goals and non-goals

ORCA AI is an independent, stateless FastAPI microservice on Cloud Run. Phase 1:
employees invite `orcabot@orcarehab.com` to a Google Calendar meeting with Google Meet; after
the meeting ORCA AI retrieves the **native Google Meet transcript** it is authorized to read,
produces a validated structured summary with a configurable AI provider, and (after review
during the pilot) distributes it via Gmail and Google Chat.

Non-goals (Phase 1): live meeting attendance, browser automation, Recall.ai, Meet Media API,
recording infrastructure, organization-wide retrieval/RAG, Kubernetes, Redis, extra databases.

## 2. Verified Google platform facts (Dec 2026) that shape the design

| Fact | Source | Design consequence |
|---|---|---|
| Calendar invitees (not just organizers) can receive `google.workspace.meet.conference.v2.started` and `google.workspace.meet.transcript.v2.fileGenerated` events (GA, Nov 12 2025). Invitees receive **only** those two event types. | Meet REST API release notes; Workspace Events "Subscribe to Meet events" limitations | Per-meeting subscription on target `//meet.googleapis.com/spaces/{space}` for exactly those two types. No `conference.ended` → meeting end is inferred from calendar end time + reconciliation. |
| User-target subscriptions (`//cloudidentity.googleapis.com/users/{id}`) cover only spaces the user **owns**. | Workspace Events "Create subscription" | Not usable for the bot (it never owns the space). |
| Meet events never include resource data; scopes `meetings.space.readonly` (or `.created`). Delivery via Pub/Sub; `meet-api-event-push@system.gserviceaccount.com` needs Publisher on the topic. | Events auth + Meet events guides | Pub/Sub topic → authenticated push subscription → Cloud Run `/webhooks/workspace-events`; handler fetches the resource itself. |
| "If you're a meeting space owner or participant, you can call get/list on transcripts and transcripts.entries." Transcript entries deleted 30 days after the conference. | Meet "Work with artifacts" guide | Primary source = Meet REST `transcripts.entries`. Must process within 30 days. **Whether an invitee who never joined counts as "participant" is UNVERIFIED** → fallback path required. |
| Transcript Doc is saved to organizer's Drive; linked on the Calendar event when the meeting occurs at the scheduled time; with < 200 invitees, invitees in the host org get access. | Google Meet Help (transcripts) | Fallback = Calendar event attachment → Docs API read. |
| Transcription must be turned on (manually or via auto-transcription on the calendar event, subject to admin setting and edition). Inviting the bot does not enable it. | Workspace Admin Help | NO_TRANSCRIPT path with controlled organizer notification. |
| Calendar push channels: no auto-renew; headers `X-Goog-Channel-ID/Token/Expiration`, `X-Goog-Resource-ID/State`, `X-Goog-Message-Number`. | Calendar push guide | Renewal job + channel token verification + monotonic message-number replay guard. |

Items marked UNVERIFIED must be confirmed in the live tenant (see `docs/GOOGLE_WORKSPACE_SETUP.md`).

## 3. Component overview

```mermaid
flowchart LR
  subgraph Google Workspace
    CAL[Calendar API<br/>bot calendar]
    MEET[Meet REST API]
    WEV[Workspace Events API]
    DOCS[Docs API]
    GMAIL[Gmail API]
    CHAT[Chat API]
  end
  subgraph GCP
    PS[(Pub/Sub topic)]
    CT[Cloud Tasks queue]
    SCH[Cloud Scheduler]
    SM[Secret Manager]
    SQL[(Cloud SQL Postgres<br/>schema orca_ai)]
  end
  subgraph ORCA AI on Cloud Run
    WH[webhooks/]
    API[api/ routes]
    WK[workers/ job runner]
    MT[meetings/ orchestration]
    INT[integrations/]
    AI[intelligence/]
    NT[notifications/]
    SEC[security/ permissions/ audit/]
    DB[database/ repos + UoW]
  end
  CAL -- push --> WH
  WEV --> PS -- OIDC push --> WH
  SCH -- OIDC --> API
  WH --> DB
  WH --> CT
  CT -- OIDC --> API --> WK --> MT
  MT --> INT --> CAL & MEET & DOCS & WEV
  MT --> AI --> LLM[(Approved AI provider)]
  MT --> NT --> GMAIL & CHAT
  MT --> SEC
  MT --> DB --> SQL
  INT --> SM
```

### Meeting workflow

```mermaid
sequenceDiagram
  participant Org as Organizer
  participant Cal as Google Calendar
  participant App as ORCA AI (Cloud Run)
  participant DB as Postgres
  participant Ev as Workspace Events / PubSub
  participant Meet as Meet REST / Docs
  participant LLM as AI provider
  participant Rev as Reviewer
  Org->>Cal: create event + invite orcabot@
  Cal-->>App: push notification (channel token)
  App->>DB: enqueue CALENDAR_SYNC (idempotent)
  App->>Cal: events.list(syncToken, singleEvents)
  App->>App: policy: internal organizer? pilot allowlist? Meet link? synthetic guard?
  App->>Cal: patch bot responseStatus=accepted (if mode allows)
  App->>DB: meeting + instance SCHEDULED
  App->>Ev: subscriptions.create(//meet.googleapis.com/spaces/X, [conference.started, transcript.fileGenerated])
  Ev-->>App: conference.v2.started → IN_PROGRESS (record conference_record_name for instance)
  Note over App: no ended event for invitees → reconcile after scheduled end → AWAITING_TRANSCRIPT
  Ev-->>App: transcript.v2.fileGenerated → TRANSCRIPT_READY
  App->>DB: enqueue ANALYZE_MEETING
  App->>Meet: transcripts.entries.list (fallback: event attachment → Docs)
  App->>LLM: structured analysis (untrusted transcript delimited)
  App->>DB: summary (validated) → PENDING_REVIEW
  Rev->>App: approve (API)
  App->>App: recipient authorization (organizer-only default)
  App->>DB: deliveries (unique per summary/channel/recipient)
  App-->>Org: Gmail recap + Chat card
  App->>DB: COMPLETED, audit, purge temporary transcript per policy
```

## 4. Lifecycle

States and allowed transitions: `app/domain/lifecycle.py` (authoritative).
Unit of processing = **meeting instance** (one occurrence; `calendar_event_id` is unique,
recurring instances have distinct ids). Transcripts are associated with an instance through the
conference record whose `start_time` is within the instance's scheduled window (default
tolerance: start − 30 min … end + 60 min, closest start wins). A conference record can be
bound to at most one instance (`meeting_instances.conference_record_name` UNIQUE). This
prevents reused Meet URLs / recurring meetings from cross-associating transcripts.

```mermaid
stateDiagram-v2
  [*] --> DISCOVERED
  DISCOVERED --> INVITED
  INVITED --> ACCEPTED
  INVITED --> SKIPPED: policy denied
  ACCEPTED --> SCHEDULED
  SCHEDULED --> SCHEDULED: rescheduled
  SCHEDULED --> IN_PROGRESS: conference.started
  SCHEDULED --> AWAITING_TRANSCRIPT: end time passed
  IN_PROGRESS --> AWAITING_TRANSCRIPT
  AWAITING_TRANSCRIPT --> TRANSCRIPT_READY
  AWAITING_TRANSCRIPT --> SKIPPED: no transcript / denied
  TRANSCRIPT_READY --> PROCESSING
  TRANSCRIPT_READY --> SKIPPED: READ_ONLY mode
  PROCESSING --> PENDING_REVIEW: approval required
  PROCESSING --> DISTRIBUTING
  PENDING_REVIEW --> DISTRIBUTING: approved
  PENDING_REVIEW --> SKIPPED: rejected
  DISTRIBUTING --> COMPLETED
  SCHEDULED --> CANCELLED
  PROCESSING --> FAILED
  FAILED --> TRANSCRIPT_READY: retry
```

## 5. Operating modes

Capability matrix: `app/domain/modes.py` (authoritative, regression-tested).
Default is **MOCK**. `Settings` refuses PRODUCTION without `ORCA_PRODUCTION_ENABLED=true`
and `ORCA_ENVIRONMENT=production`; PILOT requires an organizer allowlist; PREVIEW/PILOT force
manual approval. Outside PRODUCTION, the **real-data guard** skips any meeting not marked
synthetic (shared or private extended property `orca_synthetic=true`; organizers set it
as *shared*, since private properties never reach the bot's copy) unless
`ORCA_ALLOW_REAL_MEETING_DATA=true` **and** mode is PILOT. Delivery requires
`ORCA_DELIVERY_ENABLED=true` AND a mode with `external_delivery`.

## 6. Durable jobs, idempotency, concurrency

* `processing_jobs` is the **source of truth**. Cloud Tasks only triggers
  `POST /internal/tasks/run-job {job_id}`; Cloud Scheduler `reconcile` re-dispatches due jobs,
  so lost tasks are recovered and duplicate tasks are harmless.
* Enqueue = `INSERT … ON CONFLICT (idempotency_key) DO NOTHING`.
* Claim = atomic `UPDATE … WHERE status IN (PENDING, RETRY_SCHEDULED) AND run_after<=now
  OR (status=RUNNING AND locked_until<now) RETURNING` with a lease (`job_lease_seconds`).
  A Cloud Run restart mid-job ⇒ lease expires ⇒ reclaimed by reconcile.
* Meeting state changes use optimistic locking (`meeting_instances.version`) →
  `ConcurrencyConflict` (retryable) when two workers race.
* Retry: exponential backoff `min(base * 2^(attempt-1), max)` + jitter; non-retryable
  `OrcaError` subclasses fail permanently; `retry_after_seconds` honored for rate limits.

Idempotency key conventions (all ≤ 512 chars):

| Job | Key |
|---|---|
| CALENDAR_SYNC | `calendar-sync:push:{channel_id}:{message_number}` / `calendar-sync:sched:{YYYYmmddHHMM}` |
| PROCESS_INVITATION | `invitation:{calendar_event_id}:{sequence}:{updated_iso}` |
| ENSURE_MEET_SUBSCRIPTION | `meet-sub:{space_name}` |
| HANDLE_MEET_EVENT | `meet-event:{ce_id}` (payload = `WorkspaceEvent.model_dump(mode="json")`) |
| CHECK_TRANSCRIPT | `check-transcript:{instance_id}:{attempt_bucket}` |
| ANALYZE_MEETING | `analyze:{instance_id}:{transcript_name or docs_document_id}` |
| DISTRIBUTE_SUMMARY | `distribute:{summary_id}` |
| RENEW_SUBSCRIPTIONS / RETENTION_SWEEP | `{type}:{YYYYmmddHH}` |
| Delivery (row) | `sha256("{instance_id}:{kind}:{summary_id or '-'}:{channel}:{recipient}")` hex (email recipients lower-cased); Chat `requestId` derived from it |

Delivery exactly-once caveat: if the process dies after the provider accepted a message but
before `mark_sent`, the row stays `SENDING`. Reconciliation will **not** blindly resend
`SENDING` rows older than the lease; for Chat the deterministic `requestId` makes a resend
idempotent server-side; for Gmail (no idempotency API) such rows are flagged for operator
review instead of resent (at-most-once for email in that window).

## 7. HTTP surface (contract)

| Method & path | Caller / auth | Owner |
|---|---|---|
| `GET /healthz` | none (liveness) | A1 |
| `GET /readyz` | none (DB ping) | A1 |
| `POST /webhooks/calendar` | Google Calendar push; `X-Goog-Channel-Token` + channel id lookup + message-number replay guard | A2 (verifier A6) |
| `POST /webhooks/workspace-events` | Pub/Sub push with OIDC bearer (audience + SA email verified) | A2 (verifier A6) |
| `POST /internal/tasks/run-job` | Cloud Tasks OIDC | A1 (verifier A6) |
| `POST /internal/scheduler/reconcile` | Cloud Scheduler OIDC | A1 |
| `POST /internal/scheduler/renew-subscriptions` | Cloud Scheduler OIDC | A1 |
| `POST /internal/scheduler/retention` | Cloud Scheduler OIDC | A1 |
| `GET /api/v1/meetings` · `GET /api/v1/meetings/{id}` | Principal (Workspace ID token) | A1 (authz A6) |
| `GET /api/v1/meetings/{id}/summary` | Principal, per-meeting authz | A1 |
| `POST /api/v1/meetings/{id}/summary/approve` · `/reject` | Principal with APPROVE_SUMMARY | A1 |
| `POST /api/v1/meetings/{id}/retry` | ADMIN / IT | A1 |
| `POST /chat/events` | Google Chat app interaction events (Chat-issued bearer verified) | A5 (verifier A6) |

Principal authentication (`app/security/auth.py`, A6): verify a Google-signed ID token
(`hd` = org domain) or IAP JWT; roles from the `Directory` port. In `environment ∈ {local,test}`
only, header `X-Orca-Debug-User: email[;ROLE,ROLE]` is accepted (never in staging/prod).

## 8. Dependency-injection container (contract)

`app/container.py` (A1) exposes:

```python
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
    request_verifier: "RequestVerifier"   # A6: OIDC / channel-token verification

def build_container(settings: Settings, **overrides: Any) -> Container: ...
```

Each area exposes ONE factory the container calls (in this order). Bundles are frozen
dataclasses with exactly these attribute names:

| Owner | Factory | Returns |
|---|---|---|
| A3 | `app.database.session.create_uow_factory(settings, *, clock=None) -> tuple[AsyncEngine, UnitOfWorkFactory]` | engine + UoW factory (repos use the injected clock) |
| A6 | `app.security.factory.build_security(settings, *, uow_factory, clock, http) -> SecurityBundle` | `secrets, directory, policy, audit, redactor, request_verifier` |
| A2 | `app.integrations.factory.build_workspace(settings, *, secrets, clock, http) -> WorkspaceBundle` | `credentials, calendar, meet, docs, workspace_events, transcripts, mock: MockWorkspace or None` |
| A4 | `app.intelligence.factory.build_analyzer(settings, *, secrets, clock, http) -> MeetingAnalyzer` | analyzer |
| A5 | `app.notifications.factory.build_notifications(settings, *, google_credentials, uow_factory, policy, audit, clock, http, capabilities) -> NotificationBundle` | `email, chat, distributor, organizer_notifier` |

Additional public names other agents may rely on:

* A2 `app.integrations.google_meet.events.parse_workspace_event(event: WorkspaceEvent) -> ParsedMeetEvent`;
  `app.webhooks.router: APIRouter` (mounted by A1); `app.integrations.mock_workspace.MockWorkspace`
  (programmable fake: add events, start conferences, publish transcripts, deny access).
* A4 `app.intelligence.analyzer.TranscriptAnalyzer(provider: AIProvider, settings: Settings, clock: Clock)`
  implements `MeetingAnalyzer`; `app.intelligence.providers.mock.MockAIProvider`.
* A3 `app.database.retention.run_retention(uow: UnitOfWork, now: datetime, settings: Settings) -> RetentionReport`.
* A5 `app.api.routes.chat_app.router: APIRouter` (mounted by A1).
* A6 `app.security.auth.get_principal` (FastAPI dependency → `Principal`),
  `app.security.redaction.redact(value) -> value`.

`app.main.create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI`.
Selection: `mode == MOCK` ⇒ mock adapters; otherwise real adapters (HTTP via `httpx`, so tests
can mock Google at the HTTP layer with `respx`). `environment ∈ {local,test}` ⇒ in-memory
`SecretProvider` + `InlineDispatcher` unless overridden. Overrides replace any attribute.
`Container.run_due_jobs()` (A1) drains due jobs synchronously (used by tests and local dev).

## 9. Module ownership (Phase B)

Agents work in the same tree with **strict file ownership**. Never edit a file you don't own;
request changes from the owner via the lead. Shared contract files are lead-only.

| Owner | Paths |
|---|---|
| **Lead** | `app/domain/**`, `app/core/config.py`, `app/core/exceptions.py`, `app/core/clock.py`, `pyproject.toml`, `.env.example`, `tests/conftest.py`, `README.md`, `CLAUDE.md`, `docs/ARCHITECTURE.md`, `docs/AGENT_REPORT.md` |
| **A1 Backend** | `app/main.py`, `app/container.py`, `app/core/logging.py`, `app/core/request_context.py`, `app/api/**` (except `app/api/routes/chat_app.py`), `app/meetings/**`, `app/workers/**`, `tests/unit/backend/**`, `tests/integration/backend/**`, `docs/API.md` |
| **A2 Workspace** | `app/integrations/google_common/**`, `google_auth/**`, `google_calendar/**`, `google_meet/**`, `google_docs/**`, `google_drive/**`, `app/integrations/mock_workspace/**`, `app/integrations/transcripts.py`, `app/webhooks/**`, `scripts/authorize_bot.py`, `tests/unit/workspace/**`, `docs/GOOGLE_WORKSPACE_SETUP.md`, `docs/OAUTH_SCOPES.md` |
| **A3 Database** | `app/database/**`, `migrations/**`, `alembic.ini`, `tests/unit/database/**`, `tests/integration/database/**`, `tests/fixtures/synthetic/**`, `docs/DATABASE.md` |
| **A4 AI** | `app/intelligence/**`, `tests/unit/intelligence/**`, `tests/fixtures/transcripts/**`, `docs/AI_PROVIDERS.md` |
| **A5 Notifications** | `app/integrations/gmail/**`, `app/integrations/google_chat/**`, `app/notifications/**`, `app/api/routes/chat_app.py`, `tests/unit/notifications/**`, `docs/NOTIFICATIONS.md`, `docs/_sections/chat_gmail_setup.md` |
| **A6 Security** | `app/security/**`, `app/permissions/**`, `app/audit/**`, `tests/unit/security/**`, `tests/security/**`, `docs/SECURITY.md`, `docs/COMPLIANCE_CHECKLIST.md` |
| **A7 Infra** | `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `Makefile`, `infrastructure/**`, `.github/workflows/**`, `scripts/deploy/**`, `scripts/local_*.sh`, `docs/GOOGLE_CLOUD_SETUP.md`, `docs/DEPLOYMENT.md`, `docs/COST_ESTIMATE.md` |
| **A8 QA** | `tests/acceptance/**`, `docs/TESTING.md` |

Each agent also writes a report: `docs/agent_reports/AGENT_N.md` (implementation, tests,
docs, known limitations, outstanding dependencies, integration instructions).

## 10. Coding conventions

* Python ≥ 3.12, `from __future__ import annotations`, full type hints, `mypy --strict` clean,
  `ruff check` clean (config in `pyproject.toml`), line length 100.
* Async I/O for network and DB (`httpx.AsyncClient`, SQLAlchemy async + asyncpg).
* Google APIs are called with `httpx` against documented REST endpoints (no discovery client),
  through `app/integrations/google_common` (auth header, retries on 429/5xx with backoff,
  error mapping to `app.core.exceptions`). Timeouts on every call.
* Times: timezone-aware UTC everywhere; inject `Clock`, never call `datetime.now()` in logic.
* Logging: `logging.getLogger(__name__)`, structured `extra={...}`; **never** log transcript
  text, AI prompts/outputs, email bodies, tokens, or secrets. The JSON formatter runs every
  record through the A6 redactor (`app.security.redaction.redact`).
* Errors: raise `app.core.exceptions` types; adapters translate provider errors.
* No module-level network calls or global mutable state; everything via the container.
* Tests: `pytest` + `pytest-asyncio` (auto mode). Unit tests must not need network or DB.
  DB tests use `TEST_DATABASE_URL` (local cluster `127.0.0.1:55432`, user `orca_dev`, no
  password). During Phase B each agent uses its own database `orca_test_aN`.
  Synthetic data only: people use `@orcarehab.com`-style fake names (e.g. `alex.rivera@orcarehab.com`),
  externals use `example.com`; no real employee or patient information.

## 11. Data retention defaults

| Data | Default |
|---|---|
| Transcript text | not stored (`REFERENCE_ONLY`); `TEMPORARY` ⇒ purged after `transcript_retention_days` (7) |
| Summaries, decisions, action items | `summary_retention_days` (365), then deleted |
| Audit events | `audit_retention_days` (2190 ≈ 6 years), no transcript content |
| Meet transcript entries at Google | deleted by Google 30 days after conference |

## 11a. Phone dial-in transcript source (added after Phase E)

For Workspace editions without Meet transcripts, ORCA AI can join by phone. The design is in
`docs/PHONE_DIALIN.md`. The contracts it adds:
- **Enums:** `JobType.PHONE_DIAL_IN | TRANSCRIBE_RECORDING | CHECK_TRANSCRIPTION`,
  `TranscriptSourceKind.PHONE_STT`, `PhoneSessionStatus`, and the audit actions
  `PHONE_CALL_*` / `RECORDING_DELETED`.
- **Capability:** `Capabilities.join_by_phone` (False only in READ_ONLY).
- **Ports:** `TelephonyClient`, `SpeechTranscriber` and `PhoneSessionRepository`
  (`uow.phone_sessions`).
- **Container:** `telephony` and `speech`. `transcripts` is wrapped by
  `PhoneAwareTranscriptService`.
- **Providers:** `ORCA_PHONE_PROVIDER=ringcentral` (default) publishes dial orders to Pub/Sub
  for the phone agent (`phone-agent/`, a Compute Engine VM). `twilio` calls Twilio's REST API.
  `SpeechTranscriber.submit_uri` transcribes audio the agent already uploaded.
- **Endpoints:**
  - `POST /webhooks/ringcentral/events` (Google OIDC, agent service account only);
  - `POST /webhooks/twilio/call-status` and `POST /webhooks/twilio/recording`
    (X-Twilio-Signature).
- **Lifecycle:** no new states. The dial job moves SCHEDULED → IN_PROGRESS, and the finished
  STT result moves SCHEDULED/IN_PROGRESS/AWAITING_TRANSCRIPT → TRANSCRIPT_READY, the same as
  the Meet path. Whichever source is ready first wins.
- **Idempotency keys:**
  - `phone-dial:{instance}:{start_epoch}`;
  - RingCentral `call_id` = uuid5(phone session), so retried publishes are de-duplicated by
    the agent;
  - `transcribe:{RecordingSid}`;
  - `check-stt:{instance}:{n}`;
  - one `phone_sessions` row per instance, so each meeting is dialed at most once.

## 12. Future extensibility

New capabilities are added as new modules that consume the same ports (AIProvider,
MeetingPolicy, UnitOfWork, notifications) and register new job types / routes: conversational
Chat assistant (`app/notifications/chat_commands.py` interface), permission-aware retrieval
(future `pgvector` column on summaries; see `docs/DATABASE.md`), Employee Portal adapter
(`Directory`), Paylocity/Claimocity adapters under `app/integrations/`.
