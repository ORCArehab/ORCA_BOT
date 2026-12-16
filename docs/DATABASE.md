# ORCA AI — Database & Persistence

Owner: Agent 3. Code: `app/database/**`, migrations: `migrations/**` + `alembic.ini`,
tests: `tests/unit/database/**`, `tests/integration/database/**`,
synthetic fixtures: `tests/fixtures/synthetic/**`.

PostgreSQL (Cloud SQL in GCP, PostgreSQL 15+; developed against 18) is the **only** datastore.
Every table lives in one dedicated schema (`ORCA_DATABASE_SCHEMA`, default `orca_ai`) so ORCA AI
can share an existing Cloud SQL instance without touching anything else.

## 1. Entity-relationship diagram

```mermaid
erDiagram
  meetings ||--o{ meeting_instances : "has occurrences (CASCADE)"
  meeting_instances ||--o{ meeting_participants : "CASCADE"
  meeting_instances ||--o{ meeting_permissions : "CASCADE"
  meeting_instances ||--o{ meeting_transcripts : "CASCADE"
  meeting_instances ||--o{ meeting_summaries : "CASCADE"
  meeting_instances ||--o{ action_items : "CASCADE"
  meeting_instances ||--o{ notification_deliveries : "CASCADE"
  meeting_instances ||--o{ processing_jobs : "CASCADE (nullable)"
  meeting_instances ||--o{ workspace_subscriptions : "SET NULL (nullable)"
  meeting_summaries ||--o{ meeting_decisions : "CASCADE"
  meeting_summaries ||--o{ action_items : "CASCADE"
  meeting_summaries ||--o{ notification_deliveries : "CASCADE (nullable)"
  meeting_instances ||..o{ audit_events : "logical link only, no FK"

  meetings { uuid id PK; string ical_uid UK; string recurring_event_id; string title; string organizer_email; bool is_recurring; string sensitivity }
  meeting_instances { uuid id PK; uuid meeting_id FK; string calendar_event_id UK; string conference_record_name UK; string state; int version; timestamptz start_time; timestamptz end_time; string meet_space_name; timestamptz deleted_at }
  meeting_participants { uuid id PK; uuid meeting_instance_id FK; string email; bool is_organizer; bool is_internal; bool is_bot }
  meeting_permissions { uuid id PK; uuid meeting_instance_id FK; string principal_email; string permission; timestamptz revoked_at }
  meeting_transcripts { uuid id PK; uuid meeting_instance_id FK; string source; string transcript_name; string content_sha256; text content; timestamptz content_expires_at; timestamptz purged_at }
  meeting_summaries { uuid id PK; uuid meeting_instance_id FK; int revision; string status; jsonb analysis; timestamptz expires_at }
  meeting_decisions { uuid id PK; uuid summary_id FK; int position; text description; string certainty }
  action_items { uuid id PK; uuid summary_id FK; uuid meeting_instance_id FK; text description; string assignee_email; date due_date }
  notification_deliveries { uuid id PK; string kind; uuid summary_id FK; uuid meeting_instance_id FK; string channel; string recipient; string status; string idempotency_key UK; int attempts; timestamptz next_attempt_at }
  processing_jobs { uuid id PK; string job_type; string idempotency_key UK; string status; int attempts; int max_attempts; timestamptz run_after; string locked_by; timestamptz locked_until }
  workspace_subscriptions { uuid id PK; string kind; string target_resource; string external_id UK; text sync_token; bigint last_message_number; timestamptz expires_at }
  audit_events { bigint id PK; timestamptz occurred_at; string action; string actor; uuid meeting_instance_id; jsonb details }
```

## 2. Tables

| Table | Purpose |
|---|---|
| `meetings` | Calendar series (or single event) keyed by iCalUID. Recurring instances share one row. |
| `meeting_instances` | One occurrence = unit of processing and lifecycle (`state`, optimistic `version`). `calendar_event_id` unique; `conference_record_name` unique (a Meet conference binds to at most one instance). `deleted_at` = tombstone after a deletion request. |
| `meeting_participants` | Attendees per instance (rooms/resources skipped; organizer added if not listed). `is_internal` from the org/internal domains, `is_bot` for the bot account. Used for authorization. |
| `meeting_permissions` | Explicit grants beyond organizer/attendee defaults; revocation = `revoked_at`. |
| `meeting_transcripts` | Transcript **reference** per (instance, source); `content` only when persistence mode allows (see §6). |
| `meeting_summaries` | Validated AI analysis (JSONB `MeetingAnalysis`), revisioned per instance; review status. |
| `meeting_decisions`, `action_items` | Normalized children of a summary (queryable action items, e.g. "my open items"). |
| `notification_deliveries` | One row per (instance, kind, summary, channel, recipient); dedupe key + retry tracking. Kinds: `SUMMARY`, `NO_TRANSCRIPT`, `TRANSCRIPT_ACCESS_DENIED`, `PROCESSING_FAILED`. |
| `processing_jobs` | Durable job queue — the source of truth (Cloud Tasks only triggers). |
| `workspace_subscriptions` | Calendar watch channels (+ calendar sync token) and Workspace Events (Meet) subscriptions. |
| `audit_events` | Append-only audit trail (no FK so it outlives deleted meetings; never transcript text). |

## 3. Constraints and indexes (rationale)

* **Enums** are `VARCHAR(40)` + named `CHECK` (`ck_<table>_<enum>`) instead of native PG
  enums: adding a value later is a constraint swap in a migration, no `ALTER TYPE`.
  *When an enum in `app/domain/enums.py` gains a value, a migration must recreate that CHECK.*
* Other CHECKs: `version >= 1`, `revision >= 1`, `attempts >= 0`, `max_attempts >= 1`,
  RUNNING jobs must hold a lease (`locked_by`, `locked_until`), delivery `kind` values and
  `SUMMARY ⇒ summary_id NOT NULL`, subscription `kind` ∈ {`CALENDAR_WATCH`, `MEET_EVENTS`},
  stored transcript content always has a `content_sha256`.
* Uniques that carry idempotency: `processing_jobs.idempotency_key`,
  `notification_deliveries.idempotency_key`, `meeting_instances.calendar_event_id`,
  `meeting_instances.conference_record_name`, `(meeting_instance_id, revision)`,
  `(meeting_instance_id, source)`, `(kind, target_resource)`, `external_id`.
* Job polling: partial `ix_processing_jobs_due (run_after) WHERE status IN
  ('PENDING','RETRY_SCHEDULED')`, partial `ix_processing_jobs_lease (locked_until) WHERE
  status='RUNNING'`, plus `(status, run_after)`. Finished jobs are not in the partial indexes,
  so polling cost does not grow with history.
* Other partial indexes: `meeting_transcripts(content_expires_at) WHERE content IS NOT NULL`
  (purge sweep), `notification_deliveries(next_attempt_at) WHERE status='FAILED'` (retries),
  `meeting_instances(state, updated_at) WHERE deleted_at IS NULL` (reconciliation).
  `audit_events(meeting_instance_id, occurred_at)` serves processing history.
* FKs: children of `meeting_instances`/`meeting_summaries` are `ON DELETE CASCADE`;
  `workspace_subscriptions.meeting_instance_id` is `SET NULL`; `audit_events` has no FK.

## 4. Runtime API

```python
from app.database.session import create_uow_factory
engine, uow_factory = create_uow_factory(settings, clock=clock)   # clock optional (SystemClock)

async with uow_factory() as uow:
    inst, created = await uow.meetings.upsert_from_event(event, sensitivity=..., internal_domains=..., bot_email=...)
    await uow.meetings.set_state(inst, MeetingState.INVITED, reason="invitation_received")
    job, created = await uow.jobs.enqueue(JobType.PROCESS_INVITATION, key, meeting_instance_id=inst.id)
    await uow.commit()          # nothing is committed implicitly
```

* Repositories implement every persistence Protocol in `app/domain/ports.py`. Extra helpers
  (not in the ports) are reachable through the concrete attributes `uow.meeting_repo`,
  `uow.job_repo`, `uow.summary_repo`, `uow.delivery_repo`, `uow.subscription_repo`,
  `uow.audit_repo`: `bind_conference_record`, `grant_permission`/`revoke_permission`,
  `get_instance_by_conference_record`, `extend_lease`, `cancel_for_instance`,
  `list_for_instance`, `list_retry_due`, `list_stuck_sending`, `deactivate`,
  `list_decisions`, `list_action_items`, `set_sensitivity`.
* Session settings: `expire_on_commit=False`; on leaving the `async with` block, objects are
  detached (values stay readable) and uncommitted work is rolled back. Relationships are never
  loaded implicitly — do not access `instance.participants`/`instance.meeting`; use repository
  methods. ORM reads use `populate_existing` so they never return stale identity-map state.
* "Now" comes from the injected `Clock` (FrozenClock in tests): job due-ness, leases,
  delivery retries, `updated_at` of repository writes.
* Engine: asyncpg, `pool_pre_ping`, `pool_recycle=1800`, pool size from `ORCA_DB_POOL_SIZE` /
  `ORCA_DB_MAX_OVERFLOW`, per-connection `search_path=<schema>`, `lock_timeout=10s`,
  `statement_timeout=60s`, `idle_in_transaction_session_timeout=120s`.
  `check_database(engine)` is a non-raising readiness probe. The URL is never logged
  (`safe_database_url` masks the password).
* URLs: `postgresql+asyncpg://USER:PASS@HOST:5432/DB`; `postgresql://` is normalised; Cloud SQL
  unix socket: `postgresql+asyncpg://USER:PASS@/DB?host=/cloudsql/PROJECT:REGION:INSTANCE`;
  `sslmode=` is translated to asyncpg's `ssl=`.
* Schema: ORM metadata says `orca_ai`; another `ORCA_DATABASE_SCHEMA` (validated as a plain
  lower-case identifier) is applied through `schema_translate_map` at runtime and in Alembic.

## 5. Transactions & concurrency model

Isolation level: PostgreSQL default **READ COMMITTED**. Every race is resolved by a single
conditional statement whose WHERE clause PostgreSQL re-checks against the committed row after
waiting for a row lock; there are no read-modify-write windows.

| Concern | Mechanism |
|---|---|
| Job enqueue | `INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING *`, fallback `SELECT` → `(job, created)`. |
| Job claim | One `UPDATE … SET status=RUNNING, attempts=attempts+1, locked_by, locked_until=now+lease WHERE id=:id AND ((status IN (PENDING,RETRY_SCHEDULED) AND run_after<=now) OR (status=RUNNING AND locked_until<now)) AND attempts<max_attempts RETURNING *`. A due job with exhausted attempts is set FAILED. |
| Job finish | `complete`/`fail` only apply while `status=RUNNING AND locked_by=:worker`; otherwise `ConcurrencyConflict` (lease lost) — repeat with the same final status is a no-op. `extend_lease` = heartbeat for long handlers. |
| Meeting state | `UPDATE … SET state, version=version+1 WHERE id=:id AND version=:seen RETURNING version`; 0 rows ⇒ `ConcurrencyConflict`. Plain ORM attribute edits are versioned too (`version_id_col`); `StaleDataError` at flush/commit ⇒ `ConcurrencyConflict`. |
| Calendar upsert | `INSERT … ON CONFLICT DO NOTHING` then `SELECT … FOR UPDATE`; out-of-order (older `updated`) payloads are ignored; tombstoned instances are never resurrected. **Sensitivity is monotonic**: an upsert may raise it (STANDARD < CONFIDENTIAL < HR = CLINICAL) but never lowers it (titles are organizer-editable); HR↔CLINICAL are never swapped automatically. A reviewed downgrade uses `uow.meeting_repo.set_sensitivity` (optimistic lock; caller audits). |
| Summary revision | Instance row `FOR UPDATE`, then `max(revision)+1` (UNIQUE backstop). |
| Delivery dedupe | `idempotency_key = sha256("{instance_id}:{kind}:{summary_id or '-'}:{channel}:{recipient}")`, recipient lower-cased for EMAIL; insert-or-get like jobs. |
| Delivery claim | CAS `PENDING | FAILED(next_attempt_at<=now) → SENDING` (attempts+1). `mark_*` never rewrite a final row (SENT/SUPPRESSED/ABANDONED). `mark_failed(next_attempt_at=None)` ⇒ ABANDONED. |
| Calendar replay guard | `UPDATE … SET last_message_number=:n WHERE external_id=:c AND (last IS NULL OR last<:n)`; renewal with a new channel id resets the counter. |
| Commit-time conflicts | SQLSTATE 40001/40P01/55P03 and `StaleDataError` ⇒ `ConcurrencyConflict` (retryable). |

These guarantees are tested against real PostgreSQL with concurrent sessions released by an
`asyncio.Barrier` (`tests/integration/database/test_db_concurrency.py`).

Guidance for callers: never hold a UoW open across a Google / AI network call (locks and pool
connections would be held for seconds); read → close → call → new UoW → conditional write.

## 6. Transcript persistence modes

Enforced inside `TranscriptRepository.store_content` (defence in depth — callers cannot
override it):

| `ORCA_TRANSCRIPT_PERSISTENCE` | Stored |
|---|---|
| `REFERENCE_ONLY` (default) | Google reference (conference record, transcript name, Docs id) + `content_sha256` + segment count. `content` stays NULL. |
| `TEMPORARY` | + content (JSON `Transcript`) until `min(expires_at, now + transcript_retention_days)`. |
| `PERSISTENT` | + content until the caller-provided `expires_at` (NULL = until deletion). Requires approval. |

`transcript_sha256(transcript)` (sha256 of `Transcript.text`) is the canonical hash; store the
same value in `meeting_summaries.transcript_sha256`. `load_content` never returns expired or
purged content even before the sweep runs.

## 7. Retention & deletion

`app.database.retention` (runs inside the caller's UoW; the caller commits):

* `run_retention(uow, now, settings) -> RetentionReport` — purge transcript content past
  `content_expires_at` (reference row kept, `purged_at` set, one `TRANSCRIPT_PURGED` audit per
  instance); delete summaries with `expires_at <= now` (or no expiry and older than
  `summary_retention_days`) with decisions/action items/SUMMARY deliveries cascading; delete
  system notices and finished jobs older than `summary_retention_days`; delete audit events
  older than `audit_retention_days`; one `DATA_DELETED` audit summarising the sweep.
* Meeting metadata is not kept beyond its derived data: every live instance left with **no
  summary** — because its summaries just expired, or because it ended more than
  `summary_retention_days` ago without ever getting one (skipped / no transcript) — is scrubbed
  to a tombstone (`deleted_at` set, `title` NULL, participants, explicit permissions,
  transcript references and notices deleted, open jobs cancelled) with a per-instance
  `DATA_DELETED` audit (actor `system:retention`). `meetings.title` is NULLed once a series has
  no live instance left (also done by `delete_meeting_data`). Counts:
  `RetentionReport.instances_scrubbed`, `series_titles_scrubbed`.
* `delete_meeting_data(uow, instance_id, actor, *, hard=False, reason=None)` — on request:
  deletes transcripts, summaries, deliveries, participants, explicit permissions; cancels open
  jobs; detaches subscriptions. **Soft** (default) keeps a tombstone instance (`deleted_at`,
  title scrubbed) so calendar sync never re-processes it. **Hard** deletes the instance row.
  Always writes a `DATA_DELETED` audit event (audit rows hold no content and are retained).
* `get_processing_history(uow, instance_id)` — audit events + processing jobs, oldest first.

Defaults (ARCHITECTURE §11): transcripts 7 days (TEMPORARY), summaries 365 days, audit 6 years.

## 8. Migrations (local / CI only)

```bash
# local dev database (never point these at cloud/production from a laptop)
export ORCA_DATABASE_URL=postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_ai
.venv/bin/alembic upgrade head
.venv/bin/alembic downgrade -1
.venv/bin/alembic check                      # models vs migrations parity
.venv/bin/alembic revision --autogenerate -m "describe change"   # then REVIEW by hand
.venv/bin/alembic upgrade head --sql         # offline SQL for review
.venv/bin/alembic -x db_url=postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a3_x -x schema=orca_alt upgrade head
```

* URL precedence: `-x db_url=` → `ORCA_MIGRATIONS_DATABASE_URL` (DDL role) → `ORCA_DATABASE_URL`.
* Schema precedence: `-x schema=` → `ORCA_DATABASE_SCHEMA` → `orca_ai`. The schema is created if
  missing (only checked via `pg_namespace` first, so a pre-created schema needs no CREATE
  privilege on the database); `alembic_version` lives in the app schema, never in `public`.
* **Production guard:** with `ORCA_ENVIRONMENT=production` Alembic refuses to run unless
  `-x allow_production=true` or `ORCA_MIGRATIONS_ALLOW_PRODUCTION=true` is given explicitly.
  Production migrations should run from a reviewed CI/CD job (Cloud Run job or Cloud Build)
  using the migration role, never from a workstation.
* Rules for new migrations: additive first (expand → deploy → contract), add CHECK changes for
  new enum values, create big indexes `CONCURRENTLY` in a separate non-transactional
  migration, every migration must downgrade.
* Tests: `test_db_migrations.py` runs upgrade → downgrade → upgrade on a throwaway database
  and asserts autogenerate finds no diff; also checks the alternate-schema path and the guard.

## 9. Least-privilege setup (shared Cloud SQL instance)

Script: `migrations/sql/least_privilege.sql` (idempotent; psql variables `schema`, `migrator`,
`runtime`):

* `orca_ai_migrator` — owns schema `orca_ai`, runs Alembic (DDL). Used only by the migration
  job.
* `orca_ai_app` (runtime) — `USAGE` on the schema, `SELECT/INSERT/UPDATE/DELETE` on its tables,
  `USAGE/SELECT` on its sequences (via default privileges for future tables), no `CREATE`
  anywhere, no rights on `public` or other applications' schemas, cannot modify
  `alembic_version`. Role defaults: `search_path`, `statement_timeout`,
  `idle_in_transaction_session_timeout`.
* Verified by `test_db_least_privilege.py` (runtime can do DML; `CREATE TABLE` in the schema or
  `public`, `ALTER`, `DROP`, `CREATE SCHEMA`, writes to `alembic_version` are all denied).

Sharing an existing instance:

* Prefer a **separate database** (`CREATE DATABASE orca_ai`) on the shared instance; then also
  `REVOKE ALL ON DATABASE orca_ai FROM PUBLIC` and `REVOKE TEMPORARY … FROM PUBLIC`. If the
  database itself must be shared, the dedicated schema + roles above still isolate ORCA AI.
* Size the pool for the instance's `max_connections`: Cloud Run max instances ×
  (`ORCA_DB_POOL_SIZE` + `ORCA_DB_MAX_OVERFLOW`) must stay well below what other tenants leave.
* **IAM database authentication** (recommended, no passwords): enable
  `cloudsql.iam_authentication`, create IAM users for the runtime and migration service
  accounts (`gcloud sql users create SA@PROJECT.iam --type=cloud_iam_service_account`), grant
  them the roles (`GRANT orca_ai_app TO "SA@PROJECT.iam"`), and connect through the Cloud SQL
  connector / Auth Proxy with automatic IAM authn. The SAs need `roles/cloudsql.client` and
  `roles/cloudsql.instanceUser`. Otherwise use password logins with the password in Secret
  Manager, injected as `ORCA_DATABASE_URL` (never in the image or logs).
* Back-ups / PITR are instance-level: coordinate with the instance owner; deletion requests
  (§7) are not retroactively applied to backups — document the backup retention window.

## 10. pgvector readiness (future — not implemented)

Permission-aware retrieval will add embeddings **of approved summaries only** (never raw
transcripts), in a later migration:

```sql
-- migration NNNN (requires the instance owner to allow the extension)
CREATE EXTENSION IF NOT EXISTS vector;                -- installed by the migrator/DBA
CREATE TABLE orca_ai.summary_embeddings (
  id uuid PRIMARY KEY,
  summary_id uuid NOT NULL REFERENCES orca_ai.meeting_summaries(id) ON DELETE CASCADE,
  meeting_instance_id uuid NOT NULL REFERENCES orca_ai.meeting_instances(id) ON DELETE CASCADE,
  chunk_index int NOT NULL,
  chunk_kind varchar(32) NOT NULL,          -- EXECUTIVE_SUMMARY | DECISION | ACTION_ITEM ...
  sensitivity varchar(40) NOT NULL,         -- copied from the instance for pre-filtering
  model varchar(128) NOT NULL,              -- embedding model + dimension pinned per row
  embedding vector(768) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (summary_id, chunk_index, model)
);
CREATE INDEX ON orca_ai.summary_embeddings USING hnsw (embedding vector_cosine_ops);
```

Retrieval must be **permission-scoped in SQL before ranking**, e.g. join to
`meeting_participants` / `meeting_permissions` for the caller's email (plus role-based rules
from A6, and `sensitivity` exclusions) and only then `ORDER BY embedding <=> :q LIMIT k`
(use `hnsw.iterative_scan` on pgvector ≥ 0.8 so filtered queries still return k rows).
Embeddings cascade-delete with their summary, so retention and `delete_meeting_data` cover
them automatically. Only `APPROVED` summaries are embedded; re-embedding is a job type.

## 11. Testing

```bash
# DB precedence: ORCA_A3_TEST_DATABASE_URL > TEST_DATABASE_URL > postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a3
.venv/bin/python -m pytest tests/unit/database tests/integration/database -q
```

The integration session drops/recreates schema `orca_ai` in the test database via the real
Alembic migrations and truncates all tables before each test; tests skip when PostgreSQL is
unreachable. Throwaway databases `orca_test_a3_migrations` / `orca_test_a3_lp` are created and
dropped by the migration / least-privilege tests.
