# Agent 1 — System architecture & backend: report

## Implementation summary

* **App factory** `app.main.create_app(settings=None, container=None)`: structured logging,
  `enforce_runtime_security(settings)` (A6 config guard; fatal in staging/prod), request-context
  middleware, centralized exception handlers, A1 routers, and ONE integration point
  (`EXTERNAL_ROUTERS`) mounting `app.webhooks.router` (A2) and `app.api.routes.chat_app.router`
  (A5) — missing modules only warn in local/test and are a startup error in staging/production
  (same for `app.security.auth.get_principal`). Lifespan builds the container when none is
  injected and disposes dispatcher/http/engine on shutdown. Run with
  `uvicorn --factory app.main:create_app` (A7's Dockerfile already does).
* **Container** (`app/container.py`): §8 dataclass + `organizer_notifier`, `http`, `engine`,
  `mock_workspace`, `worker_id`. `build_container(settings, **overrides)` calls A3 → A6 → A2 → A4
  → A5 factories; a factory is skipped when all its attributes are overridden; unknown
  overrides raise. `create_uow_factory(settings, clock=clock)`. Dispatcher: `InlineDispatcher`
  (local: auto-run in-process; test: record only) else `CloudTasksDispatcher`.
  `Container.run_due_jobs(max_iterations)` drains due jobs.
* **Dispatchers** (`app/workers/dispatchers.py`): Cloud Tasks HTTP task →
  `{public_base_url}/internal/tasks/run-job`, OIDC SA `tasks_invoker_service_account`,
  audience `push_auth_audience`, `dispatch_deadline=900s`, deterministic hashed task name from
  job id + attempt (`a{n}`) / reconcile stamp (`a{n}-rc{YYYYmmddHHMM}`); `AlreadyExists`
  swallowed; dispatch failures never fatal (reconcile recovers).
* **Job runner** (`app/workers/`): atomic claim with lease (worker id = `K_REVISION:host:uuid`)
  → handler → complete | fail. Backoff `min(base·2^(n-1), max)` + ≤20 % jitter,
  `retry_after_seconds` honoured, conflicts retried within ≤5 s, non-retryable errors and
  exhausted attempts fail permanently and run the handler's permanent-failure hook (lease holder
  only). Lease heartbeat every lease/3 via `extend_lease`; lost lease cancels the handler (UoW
  rolls back) → `LEASE_LOST`. `complete/fail` ConcurrencyConflict → `LEASE_LOST` no-op.
  `StaleDataError` → ConcurrencyConflict; `IntegrityError` retryable only for SQLSTATE 23505.
  Jobs enqueued by handlers are dispatched only after commit. Job error text stored = OrcaError
  `code: message` or exception class only; job logs carry `job_type`, `error_code`, no exc_info.
* **Meeting orchestration** (`app/meetings/`): `MeetingLifecycle.transition` (assert_transition,
  idempotent same-state, SCHEDULED→SCHEDULED reschedule, audit in same txn); handlers for all 9
  JobTypes (registry test enforces completeness):
  CALENDAR_SYNC (sync token on the CALENDAR_WATCH row) → PROCESS_INVITATION (3 phases, no Google
  call inside a DB txn; stale-update guard by sequence/updated; cancel / bot removed → CANCELLED;
  bot declined → SKIPPED; policy deny → SKIPPED+code; re-evaluation restores SKIPPED/CANCELLED;
  accept only if `modify_calendar` ∧ `auto_accept_invitations` ∧ needsAction; reschedule; Meet
  space resolution; ENSURE_MEET_SUBSCRIPTION) · HANDLE_MEET_EVENT (accepts A2's flat
  WorkspaceEvent payload; binds via `bind_conference_record` by space + window, closest start;
  duplicates/out-of-order tolerated; inactive instances ignored) · CHECK_TRANSCRIPT (poll until
  deadline → SKIPPED NO_TRANSCRIPT + notice; access denied → SKIPPED + notice; binds found ref)
  · ANALYZE_MEETING (trusted DB context incl. `default_timezone`; READ_ONLY verifies access then
  SKIPPED MODE_DISABLED; persistence per policy; worker time budget → AITimeout;
  ProviderNotAllowed → SKIPPED POLICY_DENIED + notice; prompt-injection warning forces
  PENDING_REVIEW; permanent failure → FAILED + PROCESSING_FAILED notice) · DISTRIBUTE_SUMMARY
  (not final → retryable) · RENEW_SUBSCRIPTIONS (calendar watch create/rotate new-then-stop-old;
  Meet subs renew/recreate for spaces still needed) · RETENTION_SWEEP (`run_retention`).
* **API** (`app/api/`): `/healthz`, `/readyz` (SELECT 1, 2 s timeout), internal task/scheduler
  endpoints (OIDC, per-endpoint SA allowlists), `/api/v1/meetings…` incl. summary preview
  (A5 `NotificationPreviewer`), approve/reject (stale-revision guard), retry (ADMIN/IT + MANAGE).
  Authz is permission-specific: status = VIEW_SUMMARY or MANAGE; content = VIEW_SUMMARY (+
  APPROVE_SUMMARY for unapproved revisions); review = APPROVE_SUMMARY; 403 if the principal holds
  some status permission, else 404; denials audited via `AuditLogger`.
* **Logging**: JSON (Cloud Logging `severity`, `logging.googleapis.com/trace|spanId|sourceLocation`,
  `request_id`, `job_id`), every record through A6 `redact` (fallback redactor + warning if
  unavailable); httpx/httpcore/google.auth/sqlalchemy.engine at WARNING. Unhandled exceptions are
  answered inside the request context (500 body + `X-Request-ID`, no internals).

## Files

`app/main.py`, `app/container.py`, `app/core/logging.py`, `app/core/request_context.py`,
`app/api/{__init__,deps,errors,middleware,schemas}.py`, `app/api/routes/{__init__,health,internal,meetings}.py`,
`app/meetings/{__init__,constants,common,lifecycle_service,calendar_handlers,meet_handlers,transcript_handlers,maintenance_handlers,registry,service}.py`,
`app/workers/{__init__,dispatchers,jobs,runner}.py`,
`tests/unit/backend/{conftest,fakes,test_workers,test_lifecycle,test_orchestration,test_api,test_logging}.py`,
`tests/integration/backend/test_backend_db.py`, `docs/API.md`, this report.

## Automated tests (actual results)

| Command | Result |
|---|---|
| `.venv/bin/pytest tests/unit/backend tests/integration/backend -q -p no:cacheprovider` | **85 passed**, 0 failed, 0 skipped (81 unit + 4 integration against `orca_test_a1`) |
| `.venv/bin/pytest -q -p no:cacheprovider` (whole tree, Phase D round 2) | 1039 passed, 1 xfailed, 1 failed (`tests/integration/database/test_db_retention.py::test_run_retention`, A3-owned, unrelated to A1 code) |
| `.venv/bin/mypy app` | clean (130 files) |
| `.venv/bin/ruff check <A1 files> tests/unit/backend tests/integration/backend` | clean |
| `.venv/bin/mypy <A1 app files>` (strict) | clean (25 files) |

Unit tests use in-memory fakes whose UoW simulates version_id_col (StaleDataError), unique
`conference_record_name` (IntegrityError 23505) and staged writes (rollback discards). Covered:
lifecycle validity/idempotency, optimistic conflict, backoff/retry/permanent/lease-lost/heartbeat,
duplicate dispatch, Cloud Tasks task shape, idempotent handlers, duplicate & out-of-order Meet
events, recurring-instance association, reschedule/cancel/restore/stale updates, polling
deadline, access denied, READ_ONLY, auto vs manual approval, AI failure paths, renewals,
retention, HTTP auth/authz/error format/request ids. Integration: full pipeline, polling →
NO_TRANSCRIPT, optimistic conflict, preview + stuck SENDING detection on real Postgres.
Note: run pytest via `python -m pytest` (or rely on the new `pythonpath=["."]`).

## Known limitations

* `list_meetings` filters `list_in_states` results in Python (N+1 policy checks, no cursor
  pagination) — fine for the pilot, not for org-wide use.
* Two concurrent ANALYZE jobs for the same instance (different transcript keys) can both call
  the AI once; only one summary survives (state re-checked under lock before persisting).
* ANALYZE_MEETING binds the conference only in CHECK_TRANSCRIPT / Meet-event paths (refs found
  directly inside ANALYZE are not re-bound).
* DELIVERY_UNCONFIRMED meetings stay DISTRIBUTING until an operator resolves them (no API yet to
  mark a stuck delivery SENT/ABANDONED).
* Stale SENDING deliveries are surfaced as `stale_sending_delivery` warnings only (no audit row,
  to avoid repeating every 10 min); an alert/log-metric on that field is needed (A7).
* `skip_reason="SUMMARY_REJECTED"` is not a `SkipReason` member (see CCR).

## Outstanding dependencies on other agents

* A7: log-based alert on `jsonPayload.event="stale_sending_delivery"`; failure metric can use
  `jsonPayload.job_type` + `jsonPayload.outcome` (`FAILED`, `LEASE_LOST`).
* A8: acceptance suite currently green against this tree.

## Contract change requests

1. `SkipReason.SUMMARY_REJECTED` (used for reviewer rejections).
2. `MeetingRepository.list_ended_before(states, end_before, limit)` and
   `list_for_principal(email, …, cursor)` to replace in-Python filtering.
3. Document `TaskDispatcher.dispatch(..., dedupe_suffix: str | None = None)` (implemented by both
   A1 dispatchers; callers use `safe_dispatch`).
4. Document the HANDLE_MEET_EVENT payload = `WorkspaceEvent.model_dump(mode="json")` (A2) —
   A1 also accepts `{"parsed": ParsedMeetEvent}`.

## Phase D fixes

* **F6**: `build_container` forwards a `directory` override into `build_security(...,
  directory=)` when the factory accepts it (signature-guarded).
* **F7**: if `distribute()` returns False and every non-final delivery is a SENDING row older
  than the lease (outcome unknown), DISTRIBUTE_SUMMARY stops retrying: the job completes, the
  meeting stays DISTRIBUTING with `state_reason=DELIVERY_UNCONFIRMED`, a `stale_sending_delivery`
  warning + one `DELIVERY_FAILED` audit (reason DELIVERY_UNCONFIRMED) are emitted, and no
  PROCESSING_FAILED notice is sent.
* **Orphaned failures**: reconcile `sweep_orphaned_failures` — instances in
  TRANSCRIPT_READY/PROCESSING/DISTRIBUTING whose latest driving job (ANALYZE/DISTRIBUTE) is
  FAILED with no active job → FAILED + a single PROCESSING_FAILED notice (idempotent; stat
  `orphaned_failures`). Uses A3's `jobs.list_for_instance`.
* **F9**: ANALYZE uses `transcripts.fetch(ref, instance=snapshot)` and persists `transcript.ref`
  (the source actually read, e.g. DOCS_ATTACHMENT fallback).

## Phase D round 2 (security review)

* **M1**: policy-denied invitations (external organizer, REAL_DATA_BLOCKED, pilot allowlist,
  NO_CONFERENCE, …) are persisted only as a tombstone — calendar_event_id/iCalUID, sequence,
  updated (idempotency/stale guard), state SKIPPED + skip_reason; no title, organizer, people,
  times or Meet coordinates (`tombstone_event`). A previously tracked pre-meeting instance that
  becomes denied is scrubbed the same way. `INVITATION_REJECTED` audit carries only
  `{code, organizer_domain}`. Acceptance tests 19/32/33 (which expect a SKIPPED row) still pass.
* **L1**: principals holding only MANAGE (e.g. ADMIN/IT on HR/CLINICAL/CONFIDENTIAL meetings)
  get `title="[restricted]"` in meeting status views, the list and the retry response.

## Review of other areas (no edits made)

* **A3 database**: `set_state`/`bind_conference_record` use `UPDATE … WHERE version=:seen
  RETURNING` and flush pending edits first — consistent with A1's ORM attribute edits (verified by
  integration tests). `claim` is a single atomic UPDATE; `expire_on_commit=False`,
  `pool_pre_ping`, `pool_recycle=1800`, `statement_timeout=60s` are Cloud Run friendly. Finding:
  last-attempt lease expiry → FAILED without hook (now covered by the reconcile sweep). `set_state` clears `skip_reason` on
  non-SKIPPED transitions (fine; intended).
* **A7 infrastructure**: `uvicorn --factory app.main:create_app`, graceful shutdown 8 s, probes on
  `/healthz`, `cpu_idle=true` is safe (all work runs inside the run-job request; nothing runs
  after the response in Cloud Run since Inline auto-run is local-only), Cloud Run request timeout
  900 s ≥ Cloud Tasks dispatch deadline 900 s ≥ A1 analysis budget cap 840 s, scheduler paths and
  OIDC audiences match A1 routes; reconcile every 10 min, renew every 6 h (A1 renews within a 36 h
  horizon), retention daily. Queue-level retries (5 attempts, 10–300 s) only cover infrastructure
  failures since `run-job` returns 2xx once the outcome is recorded.

## Integration instructions

1. Nothing to wire manually: `create_app()` builds the container from settings; tests may pass
   `create_app(settings, container)` and override `app.api.deps.principal_dependency`.
2. Cloud env vars needed by A1: `ORCA_PUBLIC_BASE_URL`, `ORCA_PUSH_AUTH_AUDIENCE`,
   `ORCA_TASKS_INVOKER_SERVICE_ACCOUNT`, `ORCA_SCHEDULER_SERVICE_ACCOUNT`, `ORCA_TASKS_QUEUE`,
   `ORCA_TASKS_LOCATION`, `ORCA_GCP_PROJECT_ID` (all set by A7's Terraform).
3. Local dev: `environment=local` ⇒ InlineDispatcher auto-runs jobs in-process; call
   `POST /internal/scheduler/reconcile` (debug verifier) or `container.run_due_jobs()`.
