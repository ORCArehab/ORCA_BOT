# Agent 7 — Cloud infrastructure and DevOps: report

## 1. Implementation summary

* **Container.** Multi-stage `Dockerfile` on `python:3.13-slim-trixie`, pinned by tag. Builder
  resolved digest `sha256:168d3a5d…`; pin by digest for releases.
  * Builds a venv from `pyproject.toml` with `AI_EXTRAS` (default `openai`; may be empty,
    `vertex`, `anthropic` or `all-providers`).
  * The runtime stage has no compilers and no pip. It runs as non-root uid 10001.
  * Environment: `PYTHONDONTWRITEBYTECODE`/`PYTHONUNBUFFERED`.
  * Exec-form CMD: `sh -c "exec uvicorn --factory app.main:create_app --port ${PORT:-8080}
    --proxy-headers --timeout-graceful-shutdown 8"`.
  * `alembic.ini` and `migrations/` are included for the migration job. There is no
    HEALTHCHECK; Cloud Run probes are used instead (documented).
  * `.dockerignore` is an **allowlist**: pyproject, README, app/, alembic.ini, migrations/.
* **Local development.**
  * `docker-compose.yml`: postgres:16 on `127.0.0.1:5433` → one-shot `migrate` (alembic) → app
    in MOCK mode, loopback only, read-only rootfs, no-new-privileges.
  * `scripts/local_db.sh`: init/start/stop/status/createdb/psql/url for the Homebrew cluster in
    `.localdb` on 55432. It mirrors the lead's `pg_ctl` flags and validates DB names.
  * `scripts/local_dev.sh`: venv → DB → migrations → uvicorn `--reload`. It forces MOCK and
    refuses a non-loopback DB.
  * `Makefile`: `install lint format typecheck test test-unit test-integration test-acceptance
    db-start db-stop migrate-local run-local docker-build compose-up compose-down tf-fmt
    tf-validate`.
* **Terraform** (`infrastructure/terraform`):
  * Modules:
    * `project_services`: APIs, `disable_on_destroy = false`, Vertex optional.
    * `iam`: 6 SAs, least-privilege bindings, and GitHub WIF restricted by attribute
      condition to repo **and** GitHub Environment.
    * `secrets`: containers only, regional replication, no versions.
    * `service`: Cloud Run v2.
      * Scaling: min 0, max 3, concurrency 20, `cpu_idle = true`, startup boost.
      * Startup and liveness probes on `/healthz`; timeout 900 s.
      * Cloud SQL volume referencing an **existing** instance by connection name.
      * Optional `create_database` (DB only, `prevent_destroy`, precondition).
      * Secrets passed through `secret_key_ref`. `run.invoker` goes to the 3 OIDC SAs, with
        optional `allUsers` (documented rationale).
      * Image and traffic drift are ignored, because CI and operators own them.
    * `jobs`: Tasks queue (rate limits, retry config), the queue-scoped enqueuer, 3 Scheduler
      jobs with OIDC (every 10 min, every 6 h, daily 03:30), and the Cloud Run Job
      `alembic upgrade head` (max_retries 0).
    * `events`: topic, push subscription (OIDC, ack 60 s, retry 10–600 s, DLQ after 10
      attempts), DLQ topic plus pull subscription, `meet-api-event-push` publisher, and
      Pub/Sub service-agent DLQ grants.
    * `monitoring`: 2 log-based metrics, 4 alert policies (disabled by default), optional
      uptime check.
    * `stack`: wiring plus Artifact Registry with immutable tags and a cleanup policy;
      per-secret accessor grants; the runtime cannot read the migrator DB URL; a
      cross-project `cloudsql.client` option; `mode_guard` preconditions mirroring the
      config invariants.
  * Environments: `envs/staging` and `envs/production` use partial `gcs` backends
    (`backend.hcl.example`) and `*.tfvars.example` files only. No project ids are hardcoded.
    The service URL is deterministic (`https://SERVICE-PROJECT_NUMBER.REGION.run.app`) to
    avoid a dependency cycle.
* `infrastructure/cloudrun/service.reference.yaml` is a review-only Knative view.
* **CI/CD** (`.github/workflows`). Every action is pinned by **commit SHA**; the SHAs were
  resolved with `git ls-remote` on 2026-12-16.
  * `ci.yml`: ruff, mypy, unit+security tests, then postgres:16 service, an alembic
    up/down/up round-trip, and integration and acceptance tests.
    * Docker build (no push), plus a non-root assertion and a `/healthz` smoke test with no DB.
    * terraform fmt and validate.
  * `deploy-staging.yml`: `workflow_dispatch` only, `environment: staging` (approval gate).
    * Authenticates through WIF (`id-token: write`, no keys).
    * Build and push, then resolve the digest.
    * Migration job update and `execute --wait`.
    * `gcloud run deploy --no-traffic --tag`, then a smoke test of the tagged URL
      (`/healthz` and `/readyz`).
    * `update-traffic` to the chosen percentage.
  * `deploy-production.yml`: same flow, plus a `v*` tag requirement, a typed confirmation and
    `environment: production`. The default canary is 10%. There is no automatic deploy.
* **`scripts/deploy/`**: `_common.sh`, `deploy_staging.sh`, `run_migrations.sh`, `promote.sh`
  and `rollback.sh` (`update-traffic --to-revisions=REV=100`). All are **dry-run by default**
  and need `--execute`. Production asks for a typed confirmation.
* **Docs**:
  * `docs/GOOGLE_CLOUD_SETUP.md`: who-does-what including org-admin items, APIs, AR, secret
    names, SAs/IAM, WIF, shared Cloud SQL (references docs/DATABASE.md), Pub/Sub plus the Meet
    publisher grant, Tasks/Scheduler, the ingress rationale, and plan-only Terraform.
  * `docs/DEPLOYMENT.md`: environment matrix with modes, local commands, staging and
    production steps, migrations, rollout and rollback, monitoring, and a runbook
    (re-authorise bot, renew subscriptions, replay jobs and DLQ, pause everything).
  * `docs/COST_ESTIMATE.md`: 25/50/100/250 h, existing vs incremental, verified prices with
    URLs and dates.

## 2. Files (all within Agent 7 ownership)

`Dockerfile`, `.dockerignore`, `docker-compose.yml`, `Makefile`, `scripts/local_db.sh`,
`scripts/local_dev.sh`, `scripts/deploy/{_common,deploy_staging,run_migrations,promote,rollback}.sh`,
`.github/workflows/{ci,deploy-staging,deploy-production}.yml`,
`infrastructure/terraform/modules/{project_services,iam,secrets,service,jobs,events,monitoring,stack}/*.tf`,
`infrastructure/terraform/envs/{staging,production}/{versions,main,variables,outputs}.tf`, `backend.hcl.example`,
`{staging,production}.tfvars.example`, `.terraform.lock.hcl` (google 7.46.2),
`infrastructure/cloudrun/service.reference.yaml`, `docs/GOOGLE_CLOUD_SETUP.md`, `docs/DEPLOYMENT.md`,
`docs/COST_ESTIMATE.md`, `docs/agent_reports/AGENT_7.md`.

## 3. Validation evidence (commands actually run)

| Check | Command | Result |
|---|---|---|
| Terraform install | `brew install hashicorp/tap/terraform` | **failed**: "Your Command Line Tools are too outdated". I downloaded the official `terraform_1.17.3_darwin_arm64.zip` from releases.hashicorp.com into the session scratchpad instead, verified it against `SHA256SUMS` (`OK`), and did not install it system-wide |
| fmt | `terraform fmt -check -recursive infrastructure/terraform` | OK |
| validate | `terraform -chdir=envs/{staging,production} init -backend=false && terraform validate` | `Success! The configuration is valid.` for both; `validate -json`: 0 errors, 0 warnings (hashicorp/google 7.46.2) |
| Make target | `make tf-validate` (with that binary on PATH) | both envs valid |
| Docker build (repo) | `docker build --build-arg AI_EXTRAS=openai -t orca-ai:dev .` | **failed**: `OSError: Readme file does not exist: README.md`. `pyproject.toml` declares `readme = "README.md"` and the lead-owned README is missing |
| Docker build (copy of the context plus a placeholder README, in the scratchpad) | same | **exit 0**, image 385 MB |
| Image checks | `docker run --entrypoint id` → `uid=10001(orca)`; `command -v pip gcc` → none; `import app.main, openai` OK | OK |
| Smoke | run with MOCK and an unreachable DB: `/healthz` → `200 {"status":"ok"}` (~1–2 s after start); `/readyz` → `503 database:error`; `docker stop` → graceful exit in 0.5 s | OK: liveness does not touch the DB, SIGTERM is handled |
| Compose | `docker compose up --no-build -d` (scratch image tagged `orca-ai:local`) | db healthy, `migrate` exited 0 (13 tables in `orca_ai`, alembic `0001`), app healthy, `/readyz` → `200 database:ok`; then `down --volumes` |
| Local DB script | `local_db.sh status/url/createdb` | running on 55432; rejects the unsafe name `bad;name` |
| Migrations | `alembic downgrade base && alembic upgrade head` on `orca_test_a7` | round-trip OK (the CI step relies on this) |
| YAML | `yaml.safe_load` on the 3 workflows, compose and service.reference.yaml | all parse |
| Shell | `bash -n` on all scripts; dry runs of `deploy_staging.sh`, `rollback.sh`, `promote.sh` | OK; validation errors trigger correctly |
| Secrets scan | grep for passwords, private keys and API-key patterns in owned files | none |
| Not run | GitHub Actions themselves; `terraform plan` (needs credentials, and is forbidden); hadolint, shellcheck and actionlint (not installed) | — |

No gcloud command was run, no cloud resource was touched, nothing was pushed or committed, and
no credentials were used.

## 4. Backend deployment-compatibility review (Agent 1)

* ✅ The `create_app` factory works with `uvicorn --factory`, and the port comes from `$PORT`.
* ✅ `/healthz` has no dependencies. `/readyz` does `SELECT 1` with a 2 s timeout and returns
  503 on failure.
* ✅ The container is built in the lifespan and disposed on shutdown (engine, httpx and
  dispatcher). SIGTERM shutdown takes 0.5 s, well under Cloud Run's 10 s.
* ✅ No migrations run at startup, and the service is stateless: jobs are DB-driven with leases.
* ✅ OpenAPI and docs are disabled in staging and production. Strict mode fails startup if the
  external routers or principal auth are missing, which is good and surfaces as a failed deploy
  smoke test.
* ⚠️ Startup does network-free work only (engine creation is lazy), so cold start is about 1–2 s.
* ⚠️ The Cloud Tasks dispatch deadline set by the dispatcher must be ≤ 900 s (the Cloud Run
  timeout) and ≤ 1800 s (the Cloud Tasks maximum). Agent 1/6 should confirm the value they set.
* ⚠️ Log fields: the job-failure log metric assumes ERROR records carry `jsonPayload.job_type`.
  Agent 1 should confirm this or tell me the field name, so I can adjust `job_failure_log_filter`.

## 5. Security requirements review (docs/SECURITY.md, Agent 6)

* §5 identities are implemented as specified, with per-secret accessor, queue-scoped enqueuer,
  actAs only on the tasks-invoker SA, `run.invoker` only for the OIDC SAs, and the Meet
  publisher limited to the topic.
* Added after reading the doc: `secretmanager.secretVersionAdder` for the runtime, **only** on
  `bot-oauth`.
* Divergence: SECURITY.md lists "`cloudsql.client` + **IAM DB user**". The infrastructure uses a
  password DB user whose URL lives in Secret Manager. The reason is that IAM DB auth over the
  Cloud Run `/cloudsql` socket needs the Cloud SQL Python Connector, which is not in the
  dependencies. See CR-2.
* "Webhook routes should still be --no-allow-unauthenticated where Google supports it": with a
  single service this is impossible, because Calendar and Chat need public invoke. Current
  design: `allUsers` invoker plus app-level verification on every route, with the OIDC SAs
  also granted `run.invoker`. Documented as a future option: the split-service design (a
  public edge for `/webhooks/calendar` and `/chat/events`, and an IAM-only internal service).
  The module supports `allow_unauthenticated = false`.

## 6. Known limitations

* Scheduler jobs are created **paused** and alert policies **disabled** by default. Operators
  enable them after the first deploy and once notification channels exist.
* The `mode_guard` preconditions were validated syntactically only, because exercising them
  needs `terraform plan`.
* Cost figures for AI models come from pages read through a summarising fetch; the doc says so.
  Cloud Monitoring alert pricing and the Workspace Events "no charge" status are marked
  UNVERIFIED.
* The org policy Domain Restricted Sharing would block the `allUsers` binding. This needs an org
  admin (documented).

## 7. Outstanding dependencies

* **Lead**: `README.md` must exist, or the image build (and `pip install .`) fails.
* **Agent 3**: `docs/DATABASE.md` should contain the role and user SQL (migrator/owner plus a
  least-privilege app user) that GOOGLE_CLOUD_SETUP §7 references. It should also confirm that
  the URL format `postgresql+asyncpg://USER:PASS@/DB?host=/cloudsql/P:R:I` is supported; per
  `session.py` it is.
* **Agent 1**: confirm the `job_type` log field and the Tasks dispatch deadline (§4).
* **Agent 2**: `scripts/authorize_bot.py` output format = JSON stored in `<prefix>-bot-oauth`
  (runbook relies on it).

## 8. Contract change requests (lead-owned files)

1. **CR-1 `.gitignore`**: add `backend.hcl` and `*.plan`. Terraform backend configs and plan
   files must not be committed. `*.tfvars` is already covered.
2. **CR-2 (optional) `pyproject.toml`**: add `cloud-sql-python-connector[asyncpg]` and
   `ORCA_DB_IAM_AUTH` (config), so that Cloud SQL IAM database authentication can remove DB
   passwords. This aligns with SECURITY.md §5.
3. **CR-3 `README.md`**: create it. It is required by `pyproject` `readme`.
4. **CR-4 `.env.example`**: the default secret names (`orca-ai-bot-oauth`, …) differ from the
   per-environment names Terraform creates (`orca-ai-stg-bot-oauth`). This is harmless, because
   Terraform sets the env vars explicitly, but a comment would avoid confusion.

## 9. Integration instructions

* Local: `make install db-start migrate-local run-local`, or `docker compose up --build` (needs
  README.md). CI needs no secrets.
* Cloud bootstrap: follow `docs/GOOGLE_CLOUD_SETUP.md` §11, which is plan-only and applied by a
  project owner. Then set the GitHub Environment variables from `terraform output`, add secret
  versions, and run `deploy-staging`.
* Terraform validation without cloud access: `make tf-validate`. It needs terraform ≥ 1.6 on
  PATH; CI pins 1.17.3.

## 10. Phase D: security review follow-up (L4/L5 + delivery alert)

* **L4.** The deployer's project-wide `roles/run.developer` is **removed**.
  * The project-wide role is now `roles/run.viewer` (read-only: describe, list revisions, poll
    operations).
  * `roles/run.developer` is granted with resource-level IAM, on the service
    (`google_cloud_run_v2_service_iam_member.deployer_developer`) and on the migration job
    (`google_cloud_run_v2_job_iam_member.deployer_developer`).
  * `actAs` stays scoped to the runtime and migrations SAs only.
  * Required reviewers on the GitHub Environments are documented as MANDATORY
    (GOOGLE_CLOUD_SETUP §6, DEPLOYMENT §9).
  * Residual risk: whether `gcloud run deploy` with only resource-level `run.developer` plus
    project `run.viewer` succeeds has not been verified against a live project. Check it on
    the first staging deploy.
* **L5.** `roles/cloudsql.client` is no longer granted in the iam module.
  * The stack module grants it (`google_project_iam_member.cloudsql_client`) for the runtime
    and migrations SAs, in the instance's project, with the IAM condition
    `resource.type == "sqladmin.googleapis.com/Instance" && resource.name == "projects/P/instances/I"`.
  * P and I are parsed from `cloudsql_connection_name`; `cloudsql_project_id` overrides P.
* **Delivery alert.** New log metric `<prefix>-delivery-unconfirmed` and alert policy
  `delivery_unconfirmed`.
  * Filter: `jsonPayload.event="stale_sending_delivery" OR jsonPayload.audit_details.reason="DELIVERY_UNCONFIRMED"`.
    These are the field names emitted by `app/meetings/service.py`,
    `app/meetings/maintenance_handlers.py` and the `orca.audit` mirror.
  * Caveat: `maintenance_handlers` audits through `append_audit(uow, …)`. If that path does not
    mirror to `orca.audit`, the `stale_sending_delivery` WARNING still triggers the alert.
* **Re-validated** with the scratchpad terraform 1.17.3: `fmt -check` OK; `init -backend=false`
  plus `validate` OK for staging and production, with 0 errors and 0 warnings each. No
  plan/apply was run.
