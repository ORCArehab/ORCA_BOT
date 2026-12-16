# Agent 3 — Database & Persistence: report

## Implementation summary

* **Engine / UoW** — `app/database/session.py`: `create_uow_factory(settings, *, clock=None)
  -> (AsyncEngine, SqlAlchemyUnitOfWorkFactory)`. asyncpg, pool from settings, `pool_pre_ping`,
  per-connection `search_path` + lock/statement/idle timeouts, URL normalisation
  (`postgresql://`, Cloud SQL unix socket `?host=/cloudsql/...`, `sslmode`→`ssl`), schema name
  validation, `schema_translate_map` for a non-default `ORCA_DATABASE_SCHEMA`,
  `safe_database_url` (password masked; the URL is never logged), `check_database(engine)`.
  `app/database/uow.py`: `SqlAlchemyUnitOfWork` (one session per block, explicit commit,
  rollback on exception or missing commit, objects detached and still readable after the
  block, `StaleDataError` / SQLSTATE 40001/40P01/55P03 → `ConcurrencyConflict`).
* **Repositories** (`app/database/repositories/`) implement every persistence Protocol in
  `app/domain/ports.py`: idempotent job enqueue (`ON CONFLICT DO NOTHING RETURNING` + fallback
  select), atomic claim with lease in a single `UPDATE … RETURNING` (exhausted due jobs → FAILED),
  lease-checked complete/fail, optimistic locking on `meeting_instances.version` (explicit
  versioned UPDATE in `set_state`, ORM `version_id_col` for attribute edits), race-safe calendar
  upsert (insert-or-nothing + `FOR UPDATE`, out-of-order guard, tombstones never resurrected),
  participants sync (internal by domain, bot flag, rooms skipped, organizer added), delivery
  dedupe key per the ports docstring + CAS claim + retry/abandon/suppress tracking, monotonic
  calendar message-number guard (atomic conditional UPDATE, reset on channel renewal), summary
  revisions + decisions + action items, policy-enforced transcript content storage + sha256,
  purge. Extras: `bind_conference_record`, `grant/revoke_permission`, `extend_lease`
  (heartbeat), `cancel_for_instance`, `list_retry_due`, `list_stuck_sending`, etc.
* **Retention** — `app/database/retention.py`: `run_retention(uow, now, settings) ->
  RetentionReport`, `delete_meeting_data(uow, instance_id, actor, *, hard=False, reason=None)`
  (soft tombstone by default; always audits `DATA_DELETED`), `get_processing_history(uow, id)`.
  None of them commit; the caller commits.
* **Schema** — `app/database/models.py` hardened (see "Schema changes").
* **Alembic** — `alembic.ini`, async `migrations/env.py` (URL from `-x db_url` /
  `ORCA_MIGRATIONS_DATABASE_URL` / `ORCA_DATABASE_URL`; schema created if missing; version table
  in the app schema; translate map for other schemas; **refuses ORCA_ENVIRONMENT=production**
  unless `-x allow_production=true` or `ORCA_MIGRATIONS_ALLOW_PRODUCTION=true`), reviewed
  initial migration `migrations/versions/0001_initial_schema.py`.
* **Least privilege** — `migrations/sql/least_privilege.sql` (migrator = schema owner/DDL,
  runtime = DML only; verified by a test).
* **Synthetic fixtures** — `tests/fixtures/synthetic/` (single, weekly recurring ×3 sharing one
  Meet space, rescheduled before/after, cancelled, external organizer, external participant,
  HR-sensitive; conference records + transcript refs; people directory; deterministic fake
  transcript generator). Fictional `@orcarehab.com` / `@example.com` only.
* **Docs** — `docs/DATABASE.md` (Mermaid ER, table purposes, constraint/index rationale,
  concurrency model, persistence modes, retention, local migration commands, least privilege,
  shared Cloud SQL + IAM DB auth, pgvector future design).

## Files

`app/database/{models,session,uow,retention}.py`,
`app/database/repositories/{__init__,base,meetings,jobs,transcripts,summaries,deliveries,subscriptions,audit}.py`,
`alembic.ini`, `migrations/{env.py,script.py.mako}`, `migrations/versions/0001_initial_schema.py`,
`migrations/sql/least_privilege.sql`, `tests/fixtures/synthetic/{__init__.py,calendar_events.json,people.json,transcripts_meta.json}`,
`tests/unit/database/{test_db_unit_session,test_db_unit_fixtures}.py`,
`tests/integration/database/{conftest,a3_db_helpers,test_db_meetings,test_db_jobs,test_db_transcripts_summaries,test_db_deliveries,test_db_subscriptions_audit,test_db_concurrency,test_db_retention,test_db_migrations,test_db_uow,test_db_least_privilege}.py`,
`docs/DATABASE.md`, this report.

## Phase D fixes (lead security review)

* **M2** — `run_retention` now scrubs meeting metadata: any live instance with no remaining
  summary (summaries just expired, or ended > `summary_retention_days` ago without one) becomes
  a tombstone (title NULL, `deleted_at`, participants/permissions/transcript refs/notices
  deleted, open jobs cancelled) + per-instance `DATA_DELETED` audit; `meetings.title` is NULLed
  when a series has no live instance (also in `delete_meeting_data`). Shared helper
  `_scrub_instance`. New report fields `instances_scrubbed`, `series_titles_scrubbed`.
* **L2** — sensitivity is monotonic in `upsert_from_event` (instance in Python, series via SQL
  CASE on rank): STANDARD < CONFIDENTIAL < HR = CLINICAL; never lowered or swapped
  automatically. Explicit reviewed downgrade: `uow.meeting_repo.set_sensitivity`.
* Tests honour `TEST_DATABASE_URL` when `ORCA_A3_TEST_DATABASE_URL` is unset (default
  `orca_test_a3`). Note: the root conftest always sets `TEST_DATABASE_URL` (orca_test), and the
  A3 session fixture DROPs/re-migrates schema `orca_ai` in that DB at start and end of the
  session — fine for a dedicated test DB, but don't share it with a concurrently running suite.
* New tests: monotonic sensitivity (2 integration + 1 unit), retention scrub of expired /
  old-unsummarized instances, series-title scrub on deletion.

## Tests

```
ORCA_A3_TEST_DATABASE_URL=postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_test_a3 \
  .venv/bin/python -m pytest tests/unit/database tests/integration/database -q
92 passed in 5.57s   (24 unit, 68 integration; 0 failed, 0 skipped)
Full suite (same env): .venv/bin/python -m pytest tests -q -> 1046 passed, 1 xfailed
.venv/bin/mypy app -> Success: no issues found in 130 source files
.venv/bin/ruff check app/database migrations tests/unit/database tests/integration/database tests/fixtures/synthetic   -> All checks passed!
.venv/bin/mypy --strict app/database migrations/env.py   -> Success: no issues found in 15 source files
```

Coverage highlights: every repository method; concurrency against real PostgreSQL with
competing sessions released by `asyncio.Barrier` (6 concurrent job claims → exactly 1 winner;
2 concurrent `set_state` → exactly 1 `ConcurrencyConflict`; concurrent ORM flushes → 1
conflict; 6 concurrent delivery claims → 1 SENDING; concurrent enqueue / delivery
get_or_create / calendar upsert → single row; 3 concurrent summary creates → revisions 1,2,3;
concurrent replay-guard → single acceptance); retention + soft/hard deletion; migrations
upgrade→downgrade→upgrade on a throwaway DB with autogenerate-diff == []; alternate schema
end-to-end; production guard; CHECK constraints; least-privilege roles (runtime denied
CREATE/ALTER/DROP/CREATE SCHEMA/alembic_version writes).

DB used: `orca_test_a3` (override `ORCA_A3_TEST_DATABASE_URL`); throwaway DBs
`orca_test_a3_migrations`, `orca_test_a3_lp` and temporary roles `orca_test_a3_lp_*` are created
and dropped by the tests.

## Schema changes vs. the lead draft (no renames/removals of used columns)

* Enum columns now emit named CHECK constraints (`create_constraint=True`).
* Added CHECKs (version/revision/attempts/max_attempts, RUNNING ⇒ lease, delivery kind +
  SUMMARY ⇒ summary_id, subscription kind, content ⇒ sha256).
* Added partial indexes (jobs due / lease, transcript purge, delivery retry, live instances)
  and `(status, run_after)`, `audit_events(meeting_instance_id, occurred_at)`; **removed** the
  now-redundant single-column indexes on `processing_jobs.status`, `processing_jobs.run_after`,
  `audit_events.meeting_instance_id`.
* Added columns: `meeting_transcripts.start_time/end_time` (TranscriptRef round-trip),
  `notification_deliveries.status_reason` (suppression reason).
* `created_at/updated_at` now have Python-side defaults (+ server default) so values are never
  expired/lazy-loaded under asyncio; `participants` relationship `passive_deletes=True`.

## Review of Agent 1 (app/workers, app/meetings) — findings

1. **Lease-lost not handled (medium).** `JobRepository.complete/fail` raise
   `ConcurrencyConflict` when the lease was lost (job reclaimed by another worker).
   `JobRunner._run` / `_record_failure` do not catch it, so it escapes to the HTTP handler
   (500 → Cloud Tasks retry, which is then `NOT_CLAIMED`; also skips `on_permanent_failure`).
   Suggest: catch `ConcurrencyConflict` around complete/fail, log "lease lost", return
   `NOT_CLAIMED`.
2. **No lease heartbeat (medium).** `ANALYZE_MEETING` can exceed `job_lease_seconds=300`
   (`ai_timeout_seconds=120` × up to 3 tries + chunking). Reconcile would then reclaim and
   run a duplicate AI analysis (data stays consistent — revisions serialize — but cost and
   duplicate review items). Use `uow.job_repo.extend_lease(job_id, worker_id, lease)`
   periodically, or set the lease above the worst case.
3. **Conference binding via attribute assignment (low/medium).** `meet_handlers` sets
   `inst.conference_record_name = record_name`; if another instance already owns that record
   the UNIQUE violation surfaces as `IntegrityError` at flush → mapped to retryable
   `ConcurrencyConflict` → retried until the job FAILs for a deterministic condition. Use
   `uow.meeting_repo.bind_conference_record(inst, name)` (savepoint, returns False cleanly).
4. **`normalize_error` treats every `IntegrityError` as retryable (low).** CHECK/FK violations
   are bugs, not races; only SQLSTATE 23505 (unique) should map to `ConcurrencyConflict`.
5. Good: network calls (Calendar respond, Meet resolve, Workspace Events, distributor) happen
   outside UoW blocks; container passes the clock to `create_uow_factory`; the retention
   handler commits after `run_retention` (matches the no-commit contract); `deleted_at`
   tombstones are honoured in service reads.

## Known limitations

* Rows added via the ORM without explicit timestamps (participants, decisions/action items,
  audit without `occurred_at`) use wall-clock `created_at`; repository UPDATEs and summaries
  use the injected clock.
* Retention runs as one transaction without batching (fine for Phase-1 volumes; batch if
  tables grow to millions of rows).
* `record_message_number` returns False for unknown channels as well as replays.
* Gmail rows stuck in `SENDING` are only listed (`list_stuck_sending`); the operator-review
  policy belongs to A5/A1.
* Backups/PITR are not affected by deletion requests (documented).
* pgvector is documented only (no extension/table created).

## Outstanding dependencies

* A1: findings 1–3 above (optional `extend_lease`, `bind_conference_record` usage).
* A7: run Alembic from a CI/CD migration job with the migrator role (`ORCA_MIGRATIONS_DATABASE_URL`);
  apply `least_privilege.sql` when provisioning Cloud SQL; IAM DB auth for SAs.

## Contract change requests (lead)

1. `pyproject.toml`: add `pythonpath = ["."]` to `[tool.pytest.ini_options]` — with the bare
   `.venv/bin/pytest` entry point `import app` fails (only `python -m pytest` works today).
2. ARCHITECTURE §6 table says the delivery key is `sha256("{summary_id}:{channel}:{recipient}")`;
   the ports docstring (implemented) is `sha256("{instance_id}:{kind}:{summary_id or '-'}:{channel}:{recipient}")`
   with EMAIL recipients lower-cased — please align the doc.
3. ARCHITECTURE §8: document the optional `clock` kwarg of `create_uow_factory` (A1 already
   passes it).
4. Optional: promote `extend_lease`, `bind_conference_record`, `list_stuck_sending`,
   `list_retry_due` into the ports so other agents can type against them.
5. Any new value in `app/domain/enums.py` used by a DB column requires a migration that
   recreates the corresponding `ck_<table>_<enum>` CHECK constraint.
6. Test DB variable: precedence `ORCA_A3_TEST_DATABASE_URL` > `TEST_DATABASE_URL` > `orca_test_a3`.

## Integration instructions

* Container: `engine, uow_factory = create_uow_factory(settings, clock=clock)`; readiness:
  `await check_database(engine)`; shutdown: `await engine.dispose()`.
* Always `await uow.commit()`; never hold a UoW across Google/AI calls; treat
  `ConcurrencyConflict` as retryable. Read relationships through repository methods only.
* Retention: `report = await run_retention(uow, clock.now(), settings); await uow.commit()`.
  Deletion: `await delete_meeting_data(uow, instance_id, principal.email, reason=...)` then commit.
* Hash transcripts with `app.database.repositories.transcript_sha256` and pass it to
  `summaries.create(..., transcript_sha256=...)`.
* Migrations locally: `ORCA_DATABASE_URL=... .venv/bin/alembic upgrade head` (see docs/DATABASE.md §8).
