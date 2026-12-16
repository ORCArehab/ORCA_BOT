# Deploying and operating ORCA AI

This guide covers local development, staging and production deployment, migrations, rollout and
rollback, monitoring, and the operational runbook. Google Cloud prerequisites are in
`docs/GOOGLE_CLOUD_SETUP.md`.

## 1. Environment matrix

| | local | test (CI) | staging | production |
|---|---|---|---|---|
| `ORCA_ENVIRONMENT` | `local` | `test` | `staging` | `production` |
| Allowed `ORCA_MODE` | `MOCK` (default) | `MOCK` | `MOCK`, `READ_ONLY`, `PREVIEW`, `PILOT` | `READ_ONLY`, `PREVIEW`, `PILOT`, `PRODUCTION`* |
| Runtime | uvicorn `--reload` or docker compose | pytest | Cloud Run `orca-ai-staging` | Cloud Run `orca-ai` |
| Database | Homebrew cluster `127.0.0.1:55432`, or compose `127.0.0.1:5433` | `postgres:16` service container | DB `orca_ai_staging` on the shared Cloud SQL instance | DB `orca_ai` on the shared Cloud SQL instance |
| Secrets | `ORCA_LOCAL_SECRET__*` (in-memory, dev only) | same | Secret Manager `orca-ai-stg-*` | Secret Manager `orca-ai-prd-*` |
| Google / AI calls | none (mock adapters) | none (respx; unmocked hosts fail) | real APIs; only **synthetic** meetings unless PILOT + `ALLOW_REAL_MEETING_DATA` | real |
| Delivery | off | off | off unless explicitly enabled for allowlisted test recipients | per mode + `ORCA_DELIVERY_ENABLED` |
| Deploy trigger | n/a | every PR | manual `deploy-staging` workflow + reviewer approval | manual `deploy-production` from a `v*` tag + reviewer approval + typed confirmation |

\* `PRODUCTION` requires `ORCA_PRODUCTION_ENABLED=true` and environment `production`. Both
`app/core/config.py` and the Terraform `mode_guard` preconditions enforce this. Recommended
progression: staging `READ_ONLY` → `PREVIEW`, then production `PILOT` (organizer allowlist,
manual approval) → `PRODUCTION` after sign-off.

## 2. Local development

```bash
make install                 # .venv with dev + all AI SDK extras
make db-start                # isolated Postgres on 127.0.0.1:55432 (scripts/local_db.sh)
make migrate-local           # alembic upgrade head against the LOCAL DB only
make run-local               # MOCK mode on http://127.0.0.1:8080 (uvicorn --reload)
# or all-in-one:
./scripts/local_dev.sh
```

`scripts/local_dev.sh` and the Makefile force `ORCA_ENVIRONMENT=local`, `ORCA_MODE=MOCK`, the
mock AI provider and `ORCA_DELIVERY_ENABLED=false`. `local_dev.sh` refuses any non-loopback
`ORCA_DATABASE_URL`.

Docker:

```bash
make docker-build                     # local image orca-ai:dev (AI_EXTRAS=openai by default; never pushed)
docker compose up --build             # postgres:16 (127.0.0.1:5433) → migrate (one-shot) → app (127.0.0.1:8080)
docker compose down --volumes         # also removes the compose DB volume
```

Quality gates (the same checks run in CI):

```bash
make lint typecheck test-unit
make test-integration test-acceptance   # need the local Postgres (TEST_DATABASE_URL)
make tf-validate                        # terraform fmt/init -backend=false/validate, no cloud access
```

## 3. Image

* Multi-stage build on `python:3.13-slim-trixie`. The runtime stage has no compilers and no
  pip, runs as non-root uid 10001, and starts with uvicorn
  `--factory app.main:create_app --port $PORT --proxy-headers --timeout-graceful-shutdown 8`.
* `AI_EXTRAS` selects which AI SDKs are installed: `openai` (default), `anthropic`, `vertex`,
  `all-providers`, or empty. Install only approved providers.
* The same image serves the Cloud Run service and the migration job (`alembic upgrade head`).

## 4. Staging deployment (step by step)

Preferred path: **GitHub Actions → `deploy-staging` → Run workflow**. Choose the branch or
commit, `run_migrations` and `traffic_percent`. A reviewer approves the `staging` environment.
The job then runs these steps:

1. Authenticates through **Workload Identity Federation**. No JSON keys are involved.
2. `docker build` → `docker push REGION-docker.pkg.dev/PROJECT/orca-ai/orca-ai:<sha12>-<run>`,
   then resolves the **digest**.
3. **Migrations**: `gcloud run jobs update <svc>-migrate --image <digest>`, then
   `gcloud run jobs execute <svc>-migrate --wait`. If this fails the workflow stops, and
   traffic is never touched.
4. `gcloud run deploy <svc> --image <digest> --no-traffic --tag c-<sha…>` creates a new
   revision that serves 0% of traffic.
5. Smoke test: `GET https://c-<sha>---<service-host>/healthz` and `/readyz` on the tagged URL.
6. `gcloud run services update-traffic <svc> --to-revisions <rev>=<traffic_percent>`. If you
   chose 0, the revision stays dark for manual checks.

Operator fallback, which needs the operator's own `gcloud auth login`:

```bash
export PROJECT_ID=... REGION=us-central1 AR_REPOSITORY=us-central1-docker.pkg.dev/$PROJECT_ID/orca-ai
export SERVICE=orca-ai-staging MIGRATION_JOB=orca-ai-staging-migrate AI_EXTRAS=openai
scripts/deploy/deploy_staging.sh                 # DRY RUN: prints every command
scripts/deploy/deploy_staging.sh --execute       # runs them (clean git tree required)
```

Every script in `scripts/deploy/` is **dry-run by default** and only acts with `--execute`.
With `--env=production` the scripts also ask for a typed confirmation.

## 5. Production deployment

`deploy-production.yml` runs only on manual dispatch, from a **`v*` tag**, with the typed
confirmation `deploy production` and approval of the `production` environment. It runs the
same steps as staging, but its default canary is **10%**. Then:

```bash
export PROJECT_ID=... REGION=us-central1 SERVICE=orca-ai
scripts/deploy/promote.sh --env=production --revision=orca-ai-000NN-xyz --percent=50 --execute
scripts/deploy/promote.sh --env=production --latest --execute     # 100%
```

There is no automatic production deploy and no production `terraform apply` in CI.

## 6. Migrations

* Migrations **never** run at app startup. They run as the Cloud Run Job `<service>-migrate`,
  which uses the migrator DB user from the `migrations-database-url` secret,
  `max_retries = 0` and a 15-minute timeout.
* Write migrations **expand/contract** (backward compatible). The currently serving revision
  must keep working on the new schema, so that rollback (§8) never needs a DB downgrade.
* Manual run: `IMAGE=... scripts/deploy/run_migrations.sh --env=staging --execute`.
* Never run `alembic` from a workstation against staging or production databases.

## 7. Gradual rollout (traffic splitting)

```bash
gcloud run revisions list --service "$SERVICE" --region "$REGION"
scripts/deploy/promote.sh --revision=<new-rev> --percent=10 --execute   # canary
# watch 5xx / job-failure alerts and logs for ~30 min
scripts/deploy/promote.sh --revision=<new-rev> --percent=50 --execute
scripts/deploy/promote.sh --latest --execute
```

Cloud Tasks, Scheduler and Pub/Sub calls are split across revisions in the same way. Because
jobs are DB-driven and idempotent, mixed revisions are safe, provided the migrations were
backward compatible.

## 8. Rollback

```bash
scripts/deploy/rollback.sh                                   # lists revisions (dry run)
scripts/deploy/rollback.sh --to=<known-good-revision> --execute [--env=production]
# = gcloud run services update-traffic SERVICE --to-revisions=<rev>=100
```

Rollback is instant and needs no rebuild. Artifact Registry keeps the last 15 images. Do not
downgrade the database. If a migration itself is faulty, write a forward fix.

## 9. Monitoring and alerting

Deploy permissions:
* The CI deployer SA holds `run.developer` only on the service and the migration job, plus
  read-only `run.viewer` at project level.
* GitHub Environment **required reviewers are mandatory** for `staging` and `production`.
* Removing the reviewers removes the only human gate, so never do it.


Terraform module `monitoring` provides:

* log-based metrics `<prefix>-job-failures` (ERROR logs with `job_type`, labelled by job type)
  and `<prefix>-migration-failures`;
* the log-based metric `<prefix>-delivery-unconfirmed`, filtered on
  `jsonPayload.event="stale_sending_delivery" OR jsonPayload.audit_details.reason="DELIVERY_UNCONFIRMED"`,
  with an alert policy. It fires when an email or Chat delivery stays in `SENDING` past the
  lease and is **not** resent. Follow the runbook under "Replay failed jobs" (check the
  recipient mailbox first);
* alert policies for job failures, 5xx count, Workspace Events **dead letters**, and migration
  errors. They are created **disabled** until `alerts_enabled = true` and
  `notification_channels` are set;
* an optional uptime check on `/healthz`.

Useful queries (Logs Explorer). Logs never contain transcript text or secrets, and the
redactor enforces this:

```
resource.type="cloud_run_revision" resource.labels.service_name="orca-ai" severity>=WARNING
resource.type="cloud_run_job" resource.labels.job_name="orca-ai-migrate"
resource.type="cloud_tasks_queue" resource.labels.queue_id="orca-ai-prd-jobs"
```

## 10. Operational runbook

### Re-authorize the bot (refresh token revoked or expired, `invalid_grant`)
1. Symptoms: Calendar or Meet calls fail with auth errors, and job failures carry the
   `AUTH`/`PERMISSION` error class.
2. A Workspace admin runs `scripts/authorize_bot.py` (see `docs/GOOGLE_WORKSPACE_SETUP.md`)
   and signs in as `orcabot@` on a trusted machine.
3. Add the new JSON as a **new version** of `<prefix>-bot-oauth`. To keep the value out of
   shell history, use `gcloud secrets versions add <prefix>-bot-oauth --data-file=-`.
4. Disable the previous version: `gcloud secrets versions disable <N> --secret <prefix>-bot-oauth`.
5. New requests read `versions/latest`. Trigger the renew-subscriptions job (next section) so
   that Calendar watch channels and Workspace Events subscriptions are re-created.

### Renew subscriptions / watch channels now
```bash
gcloud scheduler jobs run <prefix>-renew-subscriptions --location "$REGION"
gcloud scheduler jobs run <prefix>-reconcile --location "$REGION"
```
Both jobs are idempotent. The renew job keys on `{type}:{YYYYmmddHH}`.

### Replay failed jobs
* For a single meeting, call `POST /api/v1/meetings/{id}/retry` as an ADMIN/IT principal
  (`docs/API.md`). This moves `FAILED → TRANSCRIPT_READY` and re-enqueues.
* For lost or stuck tasks, run `reconcile` manually (see above). It re-dispatches due
  `processing_jobs` and reclaims expired leases. Cloud Tasks is only a trigger, so deleting
  or purging the queue never loses work.
* For Workspace Events dead letters, inspect them without acking:
  `gcloud pubsub subscriptions pull <prefix>-workspace-events-dlq-pull --limit 10`.
  Events carry no meeting content. Once the cause is fixed, `reconcile` and the transcript
  polling recover the meeting state. Ack the messages after review.
* `SENDING` Gmail deliveries older than the lease are **not** resent automatically, because
  Gmail has no idempotency key (`docs/ARCHITECTURE.md` §6). Check the recipient's mailbox
  before resending manually.

### Pause everything (incident)
```bash
for j in reconcile renew-subscriptions retention; do gcloud scheduler jobs pause <prefix>-$j --location "$REGION"; done
gcloud tasks queues pause <prefix>-jobs --location "$REGION"
# To stop outbound messages: deploy with ORCA_DELIVERY_ENABLED=false (Terraform app_env), or
# set the mode to READ_ONLY.
```
To resume, run `gcloud tasks queues resume …` and `gcloud scheduler jobs resume …`.

## 11. Deployment compatibility notes for the backend

* The service is stateless: all state lives in Postgres. Instances can be killed at any time,
  and leases plus `reconcile` recover the work.
* The service listens on `$PORT` (8080), and probes use `/healthz`, which must not touch the DB.
  `/readyz` pings the DB and is used only in the deploy smoke test.
* SIGTERM triggers graceful shutdown in 8 s (Cloud Run allows 10 s).
* Long jobs (`ANALYZE_MEETING`) run inside the `/internal/tasks/run-job` request. The Cloud
  Tasks dispatch deadline set by the app must be ≤ the Cloud Run request timeout (900 s) and
  ≤ 30 min (the Cloud Tasks HTTP maximum).

### Pilot operator notes (from final QA review)

* **Google Chat delivery is off in practice by default.** The Chat API does not reliably return
  member emails to the Chat app identity, so every space fails closed (denied + audited) unless
  the opt-in `DirectoryMemberEmailResolver` is enabled. That needs the bot scope
  `admin.directory.user.readonly`, admin approval, re-running `scripts/authorize_bot.py`, and
  the Admin SDK API enabled (`docs/_sections/chat_gmail_setup.md` §3.5). Email to the organizer
  is unaffected.
* **Directory in staging/production is empty until a real adapter ships** (Employee Portal or
  Admin SDK). Consequences: no ADMIN/IT role-based access, and a suspended or departed employee
  still listed on an invite is **not** filtered from recap recipients (QA finding R1). Keep the
  default `ORCA_RECIPIENT_POLICY=ORGANIZER_ONLY` and a PILOT organizer allowlist until then.
