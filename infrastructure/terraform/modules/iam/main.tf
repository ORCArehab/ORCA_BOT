# Dedicated, least-privilege identities for ORCA AI.
#
#   runtime         Cloud Run service identity (Cloud SQL client, log/metric writer,
#                   per-secret accessor [granted in the stack], queue enqueuer [jobs module]).
#   tasks_invoker   Identity in Cloud Tasks OIDC tokens → run.invoker on the service only.
#   scheduler       Identity in Cloud Scheduler OIDC tokens → run.invoker on the service only.
#   pubsub_pusher   Identity in Pub/Sub push OIDC tokens → run.invoker on the service only.
#   migrations      Cloud Run Job identity for `alembic upgrade head` (Cloud SQL client only).
#   deployer        CI identity (GitHub Actions via Workload Identity Federation; no keys).
#
# Project-level grants are limited to roles that cannot be scoped lower. Everything else is
# granted on the individual resource (service, queue, secret, repository, service account).

locals {
  accounts = {
    runtime       = { suffix = "runtime", display = "ORCA AI Cloud Run runtime" }
    tasks_invoker = { suffix = "tasks-invoker", display = "ORCA AI Cloud Tasks OIDC invoker" }
    scheduler     = { suffix = "scheduler", display = "ORCA AI Cloud Scheduler OIDC invoker" }
    pubsub_pusher = { suffix = "pubsub-push", display = "ORCA AI Pub/Sub push OIDC invoker" }
    migrations    = { suffix = "migrations", display = "ORCA AI database migrations job" }
    deployer      = { suffix = "deployer", display = "ORCA AI CI deployer (WIF, no keys)" }
  }

  runtime_project_roles = concat(
    [
      # roles/cloudsql.client is granted in the stack module with an IAM condition limiting
      # it to the configured instance (security review L5).
      "roles/logging.logWriter",
      "roles/monitoring.metricWriter",
      "roles/cloudtrace.agent",
    ],
    var.grant_vertex_ai_user ? ["roles/aiplatform.user"] : [],
  )

  migrations_project_roles = [
    "roles/logging.logWriter",
  ]

  # Security review L4: the deployer gets only READ-ONLY Cloud Run access project-wide
  # (describe services, list revisions, poll operations). Write access (roles/run.developer)
  # is granted on the specific service and migration job in the stack module.
  deployer_project_roles = [
    "roles/run.viewer",
  ]
}

resource "google_service_account" "this" {
  for_each = local.accounts

  project      = var.project_id
  account_id   = "${var.name_prefix}-${each.value.suffix}"
  display_name = "${each.value.display} (${var.environment})"
  description  = "Managed by Terraform (infrastructure/terraform). Environment: ${var.environment}."
}

resource "google_project_iam_member" "runtime" {
  for_each = toset(local.runtime_project_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.this["runtime"].email}"
}

resource "google_project_iam_member" "migrations" {
  for_each = toset(local.migrations_project_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.this["migrations"].email}"
}

resource "google_project_iam_member" "deployer" {
  for_each = var.enable_ci_deployer ? toset(local.deployer_project_roles) : toset([])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.this["deployer"].email}"
}

# The runtime creates Cloud Tasks whose OIDC token is minted for the tasks-invoker SA; Cloud
# Tasks requires the enqueuer to have actAs on exactly that SA (scoped, not project-wide).
resource "google_service_account_iam_member" "runtime_acts_as_tasks_invoker" {
  service_account_id = google_service_account.this["tasks_invoker"].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.this["runtime"].email}"
}

# The deployer deploys revisions/jobs that run as the runtime and migrations SAs.
resource "google_service_account_iam_member" "deployer_acts_as" {
  for_each = var.enable_ci_deployer ? toset(["runtime", "migrations"]) : toset([])

  service_account_id = google_service_account.this[each.value].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.this["deployer"].email}"
}

# Legacy projects (Pub/Sub service agent created before 2021-04-08) need the Pub/Sub service
# agent to mint OIDC tokens for the push SA. Harmless when not needed; off by default.
resource "google_service_account_iam_member" "pubsub_agent_token_creator" {
  count = var.grant_pubsub_agent_token_creator ? 1 : 0

  service_account_id = google_service_account.this["pubsub_pusher"].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:service-${var.project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

# ------------------------------------------------------------------------------------------
# Workload Identity Federation for GitHub Actions (no service-account keys).
# Only workflow jobs running in the named GitHub *Environment* of the named repository can
# impersonate the deployer (subject "repo:OWNER/REPO:environment:ENV").
# ------------------------------------------------------------------------------------------
resource "google_iam_workload_identity_pool" "github" {
  count = var.enable_ci_deployer ? 1 : 0

  project                   = var.project_id
  workload_identity_pool_id = "${var.name_prefix}-github"
  display_name              = "GitHub Actions (${var.environment})"
  description               = "OIDC federation for ORCA AI deploy workflows."
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count = var.enable_ci_deployer ? 1 : 0

  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC"

  attribute_mapping = {
    "google.subject"         = "assertion.sub"
    "attribute.repository"   = "assertion.repository"
    "attribute.environment"  = "assertion.environment"
    "attribute.ref"          = "assertion.ref"
    "attribute.workflow_ref" = "assertion.job_workflow_ref"
  }

  # Hard gate at the token-exchange step: only this repository AND this GitHub Environment.
  attribute_condition = "assertion.repository == \"${var.github_repository}\" && assertion.environment == \"${var.github_environment}\""

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "deployer_wif" {
  count = var.enable_ci_deployer ? 1 : 0

  service_account_id = google_service_account.this["deployer"].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principal://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/subject/repo:${var.github_repository}:environment:${var.github_environment}"
}
