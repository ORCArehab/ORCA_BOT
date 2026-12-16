# Google Cloud setup for ORCA AI

This guide covers the Google Cloud side only: the project, APIs, identities, secrets, Pub/Sub,
Cloud Tasks, Cloud Scheduler, Cloud Run and the shared Cloud SQL instance. The Workspace side
(the bot user, OAuth consent, Meet and Calendar settings) is in `docs/GOOGLE_WORKSPACE_SETUP.md`.
The Chat app is in `docs/NOTIFICATIONS.md`. Database roles are in `docs/DATABASE.md`.

> **Rules.** Never run `terraform apply` from a workstation without an approved change. Never
> create service-account keys. Never put secret values in Terraform, tfvars, git or CI
> variables. Everything below that changes cloud resources is a step for an authorised
> operator. The repository only ships **plan-only** tooling.

## 0. Who does what

| Step | Who | Why |
|---|---|---|
| Create or choose the GCP project(s), link billing | **Org admin / billing admin** | Needs `resourcemanager.projects.create` and billing permissions |
| Create the Terraform state bucket | Project owner | Bootstrap, outside Terraform |
| `terraform apply` (APIs, service accounts, IAM, WIF, Pub/Sub, Tasks, Scheduler, Run, AR, secrets containers) | Project owner (or a platform SA they control) | Creates IAM bindings and service accounts |
| Grant `roles/cloudsql.client` in the **Cloud SQL instance's project** (if it is a different project) | **Owner of the shared SQL project** | Cross-project IAM |
| Create the database, roles and users on the shared Cloud SQL instance | **DBA / owner of the instance** | `docs/DATABASE.md` |
| Add secret **versions** (OAuth refresh token, channel token, DB URLs, AI keys) | Security / IT admin | Values never pass through git or Terraform |
| Domain-wide settings: Meet transcription and auto-transcription, Chat app publishing, API controls (trusting the OAuth client) | **Google Workspace super admin** | Admin console only |
| Configure GitHub Environments (`staging`, `production`) with required reviewers | GitHub repo admin | Deployment approval gate |
| Org policy exceptions, if any (see §10) | **Org policy admin** | e.g. `iam.allowedPolicyMemberDomains` blocks `allUsers` |

## 1. Project prerequisites

* Use one project per environment. The recommended layout is `orca-ai-staging` and
  `orca-ai-prod`. Both envs can also live in one project, because names are prefixed
  `orca-ai-stg-*` and `orca-ai-prd-*`. Separate projects give a cleaner IAM blast radius.
* Region: `us-central1` is the default. Keep Cloud Run, Tasks, Scheduler, Pub/Sub message
  storage and Secret Manager replication in the same region as the shared Cloud SQL instance.
* A billing account must be linked. Expected incremental cost is in `docs/COST_ESTIMATE.md`.
* Tools on the operator workstation are `gcloud` and Terraform ≥ 1.6. CI pins 1.17.3.

## 2. APIs

Terraform (`modules/project_services`) enables these APIs and never disables them on destroy:
`run`, `cloudtasks`, `cloudscheduler`, `pubsub`, `secretmanager`, `sqladmin`, `artifactregistry`,
`iam`, `iamcredentials`, `sts`, `cloudresourcemanager`, `logging`, `monitoring`,
`calendar-json`, `meet`, `workspaceevents`, `docs`, `drive`, `gmail`, `chat`.
`aiplatform` is enabled only when `enable_vertex_ai = true`. Turn it on only if Gemini on
Vertex is an approved provider.

Doing it by hand, for reference only (Terraform does this):

```bash
gcloud services enable run.googleapis.com cloudtasks.googleapis.com cloudscheduler.googleapis.com \
  pubsub.googleapis.com secretmanager.googleapis.com sqladmin.googleapis.com \
  artifactregistry.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  calendar-json.googleapis.com meet.googleapis.com workspaceevents.googleapis.com \
  docs.googleapis.com drive.googleapis.com gmail.googleapis.com chat.googleapis.com \
  --project "$PROJECT_ID"
```

The Workspace APIs are enabled in the project that owns the **OAuth client** for the bot user,
and in the project that hosts the **Chat app** configuration. Normally both are this project.

## 3. Artifact Registry

Terraform creates one Docker repository per environment: `REGION-docker.pkg.dev/PROJECT/orca-ai`.

* Tags are immutable. CI tags images `<sha12>-<run_id>` and deploys **by digest**.
* Cleanup keeps the 15 most recent versions, which is the rollback window, and deletes older
  ones after 30 days.
* Only the deployer SA has `artifactregistry.writer`, granted on the repository and not on the
  project. Cloud Run pulls with its service agent.

## 4. Secret Manager (containers only)

Terraform creates the **secret containers**, never versions. This keeps secret values out of
Terraform state entirely. Names are prefixed per environment (`orca-ai-stg-…` / `orca-ai-prd-…`):

| Secret id suffix | Content (added by an admin) | Read by |
|---|---|---|
| `bot-oauth` | JSON for the bot user's OAuth client id/secret and refresh token (created by `scripts/authorize_bot.py`) | runtime |
| `calendar-channel-token` | Random 32+ byte token for Calendar push channel verification | runtime |
| `database-url` | `postgresql+asyncpg://orca_ai_app:PASSWORD@/DBNAME?host=/cloudsql/PROJECT:REGION:INSTANCE` | runtime |
| `migrations-database-url` | Same format, but for the schema-owner/migrator user | migrations job only |
| `openai-api-key` *(only if `ai_key_secrets` contains `openai`)* | OpenAI API key | runtime |
| `anthropic-api-key` *(only if `ai_key_secrets` contains `anthropic`)* | Anthropic API key | runtime |

Gemini on Vertex needs **no key**. It uses the runtime SA with `roles/aiplatform.user`.

To add a version, an admin types or pastes the value at the prompt so that it never lands in
shell history:

```bash
gcloud secrets versions add orca-ai-stg-calendar-channel-token --data-file=- --project "$PROJECT_ID"
# then paste the value, Ctrl-D
```

Grants are made **per secret** (`roles/secretmanager.secretAccessor` on each secret). There is
no project-wide accessor role. The runtime cannot read `migrations-database-url`.

## 5. Service accounts and IAM

Terraform module `iam` creates these accounts (`<prefix>` = `orca-ai-stg` / `orca-ai-prd`):

| SA | Purpose | Grants (scope) |
|---|---|---|
| `<prefix>-runtime` | Cloud Run service identity | `cloudsql.client` **conditioned to the one shared instance** (IAM condition `resource.name == "projects/P/instances/I"`, granted in the instance's project); `logging.logWriter`, `monitoring.metricWriter`, `cloudtrace.agent` (project); `secretAccessor` (each runtime secret); `secretVersionAdder` on `bot-oauth` only (token rotation, docs/SECURITY.md §5); `cloudtasks.enqueuer` + `cloudtasks.viewer` (**the queue only**); `iam.serviceAccountUser` on **the tasks-invoker SA only**; `aiplatform.user` (project, only if Vertex is enabled) |
| `<prefix>-tasks-invoker` | Identity inside Cloud Tasks OIDC tokens | `run.invoker` on **the service only** |
| `<prefix>-scheduler` | Identity inside Cloud Scheduler OIDC tokens | `run.invoker` on the service only |
| `<prefix>-pubsub-push` | Identity inside Pub/Sub push OIDC tokens | `run.invoker` on the service only |
| `<prefix>-migrations` | Migration Cloud Run Job | `cloudsql.client` (same instance-scoped condition); `logging.logWriter` (project); `secretAccessor` on `migrations-database-url` only |
| `<prefix>-deployer` | GitHub Actions through WIF (no keys) | `run.viewer` (project, read-only: describe, list revisions, poll operations); `run.developer` **only on the service and the migration job** (resource-level IAM); `artifactregistry.writer` (repository); `iam.serviceAccountUser` on the runtime and migrations SAs only |

The app checks the SA email **and** the audience of every OIDC token it receives. The emails
reach the app as `ORCA_TASKS_INVOKER_SERVICE_ACCOUNT`, `ORCA_SCHEDULER_SERVICE_ACCOUNT` and
`ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT`, which Terraform sets on the service from the same values it
uses for IAM, so they cannot drift apart.

Google-managed identities:

* `meet-api-event-push@system.gserviceaccount.com` gets `roles/pubsub.publisher` on the
  Workspace Events **topic**. This is required for Meet event delivery.
* The Pub/Sub service agent `service-PROJECT_NUMBER@gcp-sa-pubsub.iam.gserviceaccount.com`
  gets `pubsub.publisher` on the dead-letter topic and `pubsub.subscriber` on the push
  subscription. Both are required for dead-lettering.
* Projects whose Pub/Sub service agent predates April 2021 may also need
  `grant_pubsub_agent_token_creator = true` (iam module) so that push OIDC tokens can be minted.

## 6. Workload Identity Federation for GitHub Actions

Terraform creates, per environment:

* the pool `<prefix>-github` and the provider `github-oidc` (issuer
  `https://token.actions.githubusercontent.com`);
* the **attribute condition**
  `assertion.repository == "OWNER/REPO" && assertion.environment == "<staging|production>"`;
* `roles/iam.workloadIdentityUser` on the deployer SA, granted only to
  `principal://…/subject/repo:OWNER/REPO:environment:<env>`.

The effect is that only a workflow job that runs **in the approved GitHub Environment** of this
repository can impersonate the deployer. Pull requests, forks and other branches cannot.

GitHub configuration (repo admin):

1. Create the Environments `staging` and `production`. **Required reviewers are MANDATORY** on
   both. They are the human approval gate: the WIF condition only lets jobs in these
   environments impersonate the deployer, so the reviewers decide every deploy. Disable
   "allow administrators to bypass", and
   restrict `production` to tags `v*`.
2. Add these **environment variables** (they are not secrets, and there are no keys):
   `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WORKLOAD_IDENTITY_PROVIDER` (`terraform output
   workload_identity_provider`), `GCP_DEPLOYER_SA` (`terraform output service_accounts`
   → deployer), `AR_REPOSITORY`, `CLOUD_RUN_SERVICE`, `MIGRATION_JOB`, `AI_EXTRAS`.

## 7. Sharing the existing Cloud SQL instance

ORCA AI **does not create a Cloud SQL instance**. Terraform references the existing instance
only through `cloudsql_connection_name` (`PROJECT:REGION:INSTANCE`), which mounts the Cloud SQL
connector at `/cloudsql` in the service and in the migration job. The authoritative SQL for
roles and privileges is in **`docs/DATABASE.md`**. In summary:

* Use a **dedicated database** (`orca_ai` / `orca_ai_staging`) on the shared instance, with a
  dedicated schema `orca_ai` (`ORCA_DATABASE_SCHEMA`). No other application's database is
  touched.
* Create **two users**:
  * the migrator/owner (owns schema `orca_ai`, runs DDL, used only by the migrations job);
  * the app user (`USAGE` on the schema plus `SELECT/INSERT/UPDATE/DELETE` on its tables,
    granted through `ALTER DEFAULT PRIVILEGES`, with no DDL and no access to other databases).
* Passwords go **only** into the `database-url` and `migrations-database-url` secrets. Terraform
  never manages SQL users, so passwords never reach state. `create_database = true` can create
  the empty database itself. The default is `false`, and the DBA creates it.
* Capacity: each Cloud Run instance opens up to `ORCA_DB_POOL_SIZE + ORCA_DB_MAX_OVERFLOW` (5+2)
  connections. With `max_instances = 3` that is at most 21 connections, plus 1 for the
  migration job. Confirm the instance's `max_connections` has that headroom.
* If the instance lives in **another project**, set `cloudsql_project_id`. Terraform then
  grants the instance-conditioned `cloudsql.client` there, which needs an admin of that project.
  The instance project is parsed from the connection name. Domain-scoped project ids
  (`example.com:proj`) must set `cloudsql_project_id` explicitly.
* Future option (needs an app change): Cloud SQL IAM database authentication, which removes DB
  passwords entirely. This requires the Cloud SQL Python Connector in the app. See the Agent 7
  report, "contract change requests".

## 8. Pub/Sub for Workspace Events (Meet)

Terraform module `events` creates:

* the topic `<prefix>-workspace-events` (message storage restricted to the region), and
  publisher rights for `meet-api-event-push@system.gserviceaccount.com`;
* the push subscription `<prefix>-workspace-events-push` targeting
  `https://SERVICE_URL/webhooks/workspace-events`. It uses an **OIDC token** for the
  pubsub-push SA (audience = `ORCA_PUSH_AUTH_AUDIENCE`), an ack deadline of 60 s, a retry
  backoff of 10 s to 600 s, 7-day retention and no expiry;
* the dead-letter topic `<prefix>-workspace-events-dlq` (10 delivery attempts) and a pull
  subscription `…-dlq-pull` for inspection.

The app creates the Workspace Events **subscriptions** themselves at runtime, using the bot
user's OAuth credentials. They point at `ORCA_WORKSPACE_EVENTS_TOPIC`, which is set from the
Terraform output.

## 9. Cloud Tasks and Cloud Scheduler

* The queue `<prefix>-jobs` (`ORCA_TASKS_QUEUE`) allows 5 dispatches/s and 10 concurrent, with
  5 transport-level attempts at 10 s to 300 s backoff. Business retries live in the
  `processing_jobs` table (`docs/ARCHITECTURE.md` §6). The app creates tasks that carry an OIDC
  token for the tasks-invoker SA and target `/internal/tasks/run-job`.
* Scheduler jobs use OIDC tokens for the scheduler SA with audience `ORCA_PUSH_AUTH_AUDIENCE`:

  | Job | Schedule (UTC default) | Target |
  |---|---|---|
  | `<prefix>-reconcile` | every 10 min | `POST /internal/scheduler/reconcile` |
  | `<prefix>-renew-subscriptions` | every 6 h | `POST /internal/scheduler/renew-subscriptions` |
  | `<prefix>-retention` | daily 03:30 | `POST /internal/scheduler/retention` |

  The jobs are created **paused** (`scheduler_paused = true`) until the first real image is
  deployed. Resume them with `gcloud scheduler jobs resume <name> --location REGION`.

## 10. Cloud Run service (ingress and authentication model)

* Settings: `min_instances = 0`, `max_instances = 3`, concurrency 20, 1 vCPU / 512 MiB,
  CPU allocated **only during requests** (`cpu_idle = true`) with startup CPU boost, request
  timeout 900 s, startup and liveness probes on `GET /healthz`.
* **Ingress = all, and `allUsers` has `run.invoker`.** This is a deliberate choice:
  * Google Calendar push notifications and Google Chat app events come from Google's public
    infrastructure. They cannot present an IAM-valid OIDC token for this service, so an
    IAM-protected or internal-only service would reject them.
  * Every route therefore authenticates at the **application** layer:
    * Calendar uses the channel token, a channel-id lookup and a message-number replay guard.
    * Pub/Sub, Tasks and Scheduler use Google-signed OIDC tokens, with audience and SA email
      verified.
    * Chat uses its Chat-issued bearer.
    * `/api/v1` uses a Workspace ID token or IAP JWT.

    `/healthz` and `/readyz` reveal nothing sensitive.
  * The service accounts also hold `run.invoker`, so the service keeps working if public access
    is later removed.
  * **Stricter alternative** (future): split the service in two.
    * A public "edge" service handles only `/webhooks/calendar` and `/chat/events`.
    * An IAM-protected internal service (`allow_unauthenticated = false`) handles
      `/internal/*`, `/webhooks/workspace-events` and `/api/*`. Put `/api/*` behind IAP.

    The `service` module supports `allow_unauthenticated = false` already.
* Org policy: if `constraints/iam.allowedPolicyMemberDomains` (Domain Restricted Sharing) is
  enforced, the `allUsers` binding fails. An **org policy admin** must allow it for this
  project, or adopt the split design above.

## 11. Terraform: init and plan (plan only)

```bash
cd infrastructure/terraform/envs/staging
cp backend.hcl.example backend.hcl                # set the state bucket (owner creates it)
cp staging.tfvars.example staging.tfvars          # fill ids/names: NO secret values
gcloud auth application-default login             # operator's own identity, no keys
terraform init -backend-config=backend.hcl
terraform plan -var-file=staging.tfvars -out=staging.plan
# Review the plan with a project owner. Applying is an approved change and is NOT done by
# agents or CI.
```

Validation without any cloud access (also run by CI): `make tf-validate`.

First-time order of operations for an owner applying the plan:

1. Apply. The service starts on the placeholder image `us-docker.pkg.dev/cloudrun/container/hello`
   and the scheduler jobs start paused.
2. The DBA creates the database and users (`docs/DATABASE.md`), and an admin adds the secret
   versions (§4).
3. Run the GitHub `deploy-staging` workflow. It builds, migrates, deploys and smoke-tests.
4. Resume the scheduler jobs. Authorise the bot (`docs/GOOGLE_WORKSPACE_SETUP.md`).

Terraform ignores later changes to the image and traffic split, because CI and operators manage
those with `gcloud`. Everything else drifts back on the next apply.

## 12. Things that need an org or Workspace admin

* Project creation, billing link, and any org-policy exceptions (`allUsers` invoker, see §10).
* Workspace admin console:
  * enable Meet transcripts (and auto-transcription if desired) for the relevant OUs;
  * mark the bot's OAuth client as trusted under API controls;
  * publish the Chat app to the allowed users or OUs.
* Cross-project IAM on the shared Cloud SQL project.
* Signed BAA or data-processing terms with any non-mock AI provider before adding its key
  (`docs/AI_PROVIDERS.md`, `docs/COMPLIANCE_CHECKLIST.md`).
