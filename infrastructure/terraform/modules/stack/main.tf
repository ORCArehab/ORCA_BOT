# Complete ORCA AI deployment for ONE environment. envs/<env>/ calls this module.
# Nothing here creates or modifies the shared Cloud SQL instance: the instance is referenced by
# connection name; an application database is created only if create_database = true.

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  project_number = data.google_project.this.number
  labels = merge(var.labels, {
    app         = "orca-ai"
    environment = var.environment
    managed-by  = "terraform"
  })

  # Deterministic Cloud Run URL (https://SERVICE-PROJECT_NUMBER.REGION.run.app) avoids a
  # dependency cycle between the service and the env vars / push endpoints that need its URL.
  default_base_url = "https://${var.service_name}-${local.project_number}.${var.region}.run.app"
  public_base_url  = coalesce(var.public_base_url, local.default_base_url)
  oidc_audience    = coalesce(var.oidc_audience, local.public_base_url)
  service_host     = replace(replace(local.public_base_url, "https://", ""), "/", "")

  # PROJECT:REGION:INSTANCE → instance project + name (for the conditional cloudsql.client).
  cloudsql_parts         = split(":", var.cloudsql_connection_name)
  cloudsql_project_id    = coalesce(var.cloudsql_project_id, local.cloudsql_parts[0])
  cloudsql_instance_name = local.cloudsql_parts[length(local.cloudsql_parts) - 1]

  base_secrets = {
    "bot-oauth"               = "Bot user OAuth client + refresh token JSON (orcabot@)"
    "calendar-channel-token"  = "Calendar push channel verification token"
    "database-url"            = "ORCA_DATABASE_URL for the least-privilege app DB user"
    "migrations-database-url" = "ORCA_DATABASE_URL for the schema-owner migration user"
  }
  ai_secrets = merge(
    contains(var.ai_key_secrets, "openai") ? { "openai-api-key" = "OpenAI API key" } : {},
    contains(var.ai_key_secrets, "anthropic") ? { "anthropic-api-key" = "Anthropic API key" } : {},
  )
  phone_ringcentral = var.enable_phone_dialin && var.phone_provider == "ringcentral"
  phone_twilio      = var.enable_phone_dialin && var.phone_provider == "twilio"
  phone_secrets = merge(
    local.phone_twilio ? { "twilio-auth-token" = "Twilio auth token (phone dial-in transcriber)" } : {},
    local.phone_ringcentral ? { "ringcentral-sip" = "RingCentral SIP device credentials JSON (phone agent only)" } : {},
  )
  secret_names = merge(local.base_secrets, local.ai_secrets, local.phone_secrets)

  # Phone dial-in: private transcription bucket (audio + Speech-to-Text results).
  transcription_bucket = "${var.name_prefix}-transcripts-${local.project_number}"

  # Secrets the runtime may read (the migrations URL is deliberately excluded).
  # The RingCentral SIP credentials are readable by the phone agent only (modules/phone_agent).
  runtime_secret_keys    = setsubtract(keys(local.secret_names), ["migrations-database-url", "ringcentral-sip"])
  migrations_secret_keys = toset(["migrations-database-url"])

  secret_version_path = { for k, id in module.secrets.secret_ids : k => "projects/${var.project_id}/secrets/${id}/versions/latest" }

  infra_env = merge(
    {
      ORCA_ENVIRONMENT                        = var.environment
      ORCA_MODE                               = var.mode
      ORCA_PRODUCTION_ENABLED                 = tostring(var.production_enabled)
      ORCA_LOG_JSON                           = "true"
      ORCA_LOG_LEVEL                          = var.log_level
      ORCA_SERVICE_NAME                       = var.service_name
      ORCA_PUBLIC_BASE_URL                    = local.public_base_url
      ORCA_PUSH_AUTH_AUDIENCE                 = local.oidc_audience
      ORCA_GCP_PROJECT_ID                     = var.project_id
      ORCA_GCP_REGION                         = var.region
      ORCA_DATABASE_SCHEMA                    = var.database_schema
      ORCA_GOOGLE_OAUTH_SECRET_NAME           = local.secret_version_path["bot-oauth"]
      ORCA_CALENDAR_CHANNEL_TOKEN_SECRET_NAME = local.secret_version_path["calendar-channel-token"]
      ORCA_WORKSPACE_EVENTS_TOPIC             = module.events.topic_id
      ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT        = module.iam.emails["pubsub_pusher"]
      ORCA_TASKS_INVOKER_SERVICE_ACCOUNT      = module.iam.emails["tasks_invoker"]
      ORCA_SCHEDULER_SERVICE_ACCOUNT          = module.iam.emails["scheduler"]
      ORCA_TASKS_QUEUE                        = var.queue_name
      ORCA_TASKS_LOCATION                     = var.region
      ORCA_VERTEX_LOCATION                    = var.region
    },
    contains(var.ai_key_secrets, "openai") ? { ORCA_OPENAI_API_KEY_SECRET_NAME = local.secret_version_path["openai-api-key"] } : {},
    contains(var.ai_key_secrets, "anthropic") ? { ORCA_ANTHROPIC_API_KEY_SECRET_NAME = local.secret_version_path["anthropic-api-key"] } : {},
    var.enable_phone_dialin ? {
      ORCA_PHONE_DIALIN_ENABLED = "true"
      ORCA_PHONE_PROVIDER       = var.phone_provider
      ORCA_TRANSCRIPTION_BUCKET = local.transcription_bucket
      ORCA_SPEECH_PROJECT_ID    = var.project_id
      ORCA_SPEECH_LOCATION      = var.speech_location
    } : {},
    local.phone_twilio ? {
      ORCA_TWILIO_AUTH_TOKEN_SECRET_NAME = local.secret_version_path["twilio-auth-token"]
    } : {},
    local.phone_ringcentral ? {
      ORCA_RINGCENTRAL_COMMAND_TOPIC         = module.phone_agent[0].topic_id
      ORCA_RINGCENTRAL_AGENT_SERVICE_ACCOUNT = module.phone_agent[0].service_account_email
    } : {},
  )

  # Infra-derived values win over app_env so identities/URLs cannot drift from IAM reality.
  service_env = merge(var.app_env, local.infra_env)
}

module "project_services" {
  source = "../project_services"

  project_id       = var.project_id
  enable_vertex_ai = var.enable_vertex_ai
  additional_services = concat(
    var.enable_phone_dialin ? ["speech.googleapis.com", "storage.googleapis.com"] : [],
    local.phone_ringcentral ? ["compute.googleapis.com", "pubsub.googleapis.com", "texttospeech.googleapis.com"] : [],
  )
}

module "iam" {
  source = "../iam"

  project_id           = var.project_id
  project_number       = local.project_number
  environment          = var.environment
  name_prefix          = var.name_prefix
  grant_vertex_ai_user = var.enable_vertex_ai
  enable_ci_deployer   = var.enable_ci_deployer
  github_repository    = var.github_repository
  github_environment   = var.github_environment

  depends_on = [module.project_services]
}

module "secrets" {
  source = "../secrets"

  project_id  = var.project_id
  region      = var.region
  name_prefix = var.name_prefix
  secrets     = local.secret_names
  labels      = local.labels

  depends_on = [module.project_services]
}

# Per-secret accessor grants (never project-wide secretAccessor).
resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each = local.runtime_secret_keys

  project   = var.project_id
  secret_id = module.secrets.secret_ids[each.value]
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${module.iam.emails["runtime"]}"
}

# docs/SECURITY.md §5: the runtime may rotate the bot OAuth secret (add versions) — only that one.
resource "google_secret_manager_secret_iam_member" "runtime_bot_oauth_version_adder" {
  project   = var.project_id
  secret_id = module.secrets.secret_ids["bot-oauth"]
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "serviceAccount:${module.iam.emails["runtime"]}"
}

resource "google_secret_manager_secret_iam_member" "migrations" {
  for_each = local.migrations_secret_keys

  project   = var.project_id
  secret_id = module.secrets.secret_ids[each.value]
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${module.iam.emails["migrations"]}"
}

# roles/cloudsql.client limited by IAM condition to the ONE configured instance (security
# review L5). Granted in the instance's project (cross-project requires that project's admin).
resource "google_project_iam_member" "cloudsql_client" {
  for_each = toset(["runtime", "migrations"])

  project = local.cloudsql_project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${module.iam.emails[each.value]}"

  condition {
    title       = "orca-ai-${var.environment}-only-shared-instance"
    description = "Cloud SQL client access only to the shared ORCA AI instance."
    expression  = "resource.type == \"sqladmin.googleapis.com/Instance\" && resource.name == \"projects/${local.cloudsql_project_id}/instances/${local.cloudsql_instance_name}\""
  }
}

resource "google_artifact_registry_repository" "images" {
  project       = var.project_id
  location      = var.region
  repository_id = var.artifact_repository_id
  format        = "DOCKER"
  description   = "ORCA AI container images (${var.environment})"
  labels        = local.labels

  docker_config {
    immutable_tags = true
  }

  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = var.artifact_keep_count
    }
  }

  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition {
      older_than = "2592000s" # 30 days (versions outside keep-recent)
    }
  }

  depends_on = [module.project_services]
}

resource "google_artifact_registry_repository_iam_member" "deployer_writer" {
  count = var.enable_ci_deployer ? 1 : 0

  project    = var.project_id
  location   = var.region
  repository = google_artifact_registry_repository.images.repository_id
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${module.iam.emails["deployer"]}"
}

# ---------------------------------------------------------------- phone dial-in transcription
# Audio and Speech-to-Text results hold meeting content (possible PHI): private bucket, no
# public access, no soft delete (deleted objects are really gone), objects auto-deleted after
# transcription_retention_days (the app deletes audio as soon as the transcript exists).
resource "google_storage_bucket" "transcription" {
  count = var.enable_phone_dialin ? 1 : 0

  project                     = var.project_id
  name                        = local.transcription_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = local.labels

  versioning {
    enabled = false
  }

  soft_delete_policy {
    retention_duration_seconds = 0
  }

  lifecycle_rule {
    condition {
      age = var.transcription_retention_days
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [module.project_services]
}

resource "google_storage_bucket_iam_member" "runtime_transcription" {
  count = var.enable_phone_dialin ? 1 : 0

  bucket = google_storage_bucket.transcription[0].name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${module.iam.emails["runtime"]}"
}

module "phone_agent" {
  source = "../phone_agent"
  count  = local.phone_ringcentral ? 1 : 0

  project_id                    = var.project_id
  region                        = var.region
  zone                          = var.phone_agent_zone
  name_prefix                   = var.name_prefix
  labels                        = var.labels
  image                         = var.phone_agent_image
  artifact_repository_id        = google_artifact_registry_repository.images.repository_id
  machine_type                  = var.phone_agent_machine_type
  runtime_service_account_email = module.iam.emails["runtime"]
  sip_secret_id                 = module.secrets.secret_ids["ringcentral-sip"]
  transcription_bucket          = google_storage_bucket.transcription[0].name
  events_url                    = "${trimsuffix(local.public_base_url, "/")}/webhooks/ringcentral/events"
  events_audience               = local.oidc_audience

  depends_on = [module.project_services]
}

resource "google_project_iam_member" "runtime_speech_client" {
  count = var.enable_phone_dialin ? 1 : 0

  project = var.project_id
  role    = "roles/speech.client"
  member  = "serviceAccount:${module.iam.emails["runtime"]}"
}

module "service" {
  source = "../service"

  project_id            = var.project_id
  region                = var.region
  service_name          = var.service_name
  image                 = var.initial_image
  service_account_email = module.iam.emails["runtime"]
  min_instances         = var.min_instances
  max_instances         = var.max_instances
  concurrency           = var.concurrency
  cpu                   = var.cpu
  memory                = var.memory
  env                   = local.service_env
  secret_env = {
    ORCA_DATABASE_URL = { secret = module.secrets.secret_ids["database-url"], version = "latest" }
  }
  cloudsql_connection_name = var.cloudsql_connection_name
  create_database          = var.create_database
  cloudsql_instance_name   = var.cloudsql_instance_name
  database_name            = var.database_name
  invoker_members = [
    "serviceAccount:${module.iam.emails["tasks_invoker"]}",
    "serviceAccount:${module.iam.emails["scheduler"]}",
    "serviceAccount:${module.iam.emails["pubsub_pusher"]}",
  ]
  allow_unauthenticated = var.allow_unauthenticated
  deletion_protection   = var.deletion_protection
  labels                = local.labels

  depends_on = [google_secret_manager_secret_iam_member.runtime]
}

# Security review L4: deployer write access only on this service and its migration job.
resource "google_cloud_run_v2_service_iam_member" "deployer_developer" {
  count = var.enable_ci_deployer ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = module.service.name
  role     = "roles/run.developer"
  member   = "serviceAccount:${module.iam.emails["deployer"]}"
}

resource "google_cloud_run_v2_job_iam_member" "deployer_developer" {
  count = var.enable_ci_deployer ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = module.jobs.migration_job_name
  role     = "roles/run.developer"
  member   = "serviceAccount:${module.iam.emails["deployer"]}"
}

module "events" {
  source = "../events"

  project_id                 = var.project_id
  project_number             = local.project_number
  region                     = var.region
  name_prefix                = var.name_prefix
  service_base_url           = local.public_base_url
  oidc_audience              = local.oidc_audience
  push_service_account_email = module.iam.emails["pubsub_pusher"]
  labels                     = local.labels

  depends_on = [module.project_services]
}

module "jobs" {
  source = "../jobs"

  project_id                       = var.project_id
  region                           = var.region
  name_prefix                      = var.name_prefix
  service_name                     = var.service_name
  service_base_url                 = local.public_base_url
  oidc_audience                    = local.oidc_audience
  queue_name                       = var.queue_name
  runtime_service_account_email    = module.iam.emails["runtime"]
  scheduler_service_account_email  = module.iam.emails["scheduler"]
  migrations_service_account_email = module.iam.emails["migrations"]
  scheduler_time_zone              = var.scheduler_time_zone
  scheduler_paused                 = var.scheduler_paused
  image                            = var.initial_image
  cloudsql_connection_name         = var.cloudsql_connection_name
  migration_env = {
    ORCA_ENVIRONMENT        = var.environment
    ORCA_MODE               = var.mode
    ORCA_PRODUCTION_ENABLED = tostring(var.production_enabled)
    ORCA_LOG_JSON           = "true"
    ORCA_DATABASE_SCHEMA    = var.database_schema
  }
  migration_secret_env = {
    ORCA_DATABASE_URL = { secret = module.secrets.secret_ids["migrations-database-url"], version = "latest" }
  }
  deletion_protection = var.deletion_protection
  labels              = local.labels

  depends_on = [module.service, google_secret_manager_secret_iam_member.migrations]
}

module "monitoring" {
  source = "../monitoring"

  project_id                    = var.project_id
  environment                   = var.environment
  name_prefix                   = var.name_prefix
  service_name                  = var.service_name
  service_host                  = local.service_host
  migration_job_name            = module.jobs.migration_job_name
  dead_letter_subscription_name = module.events.dead_letter_subscription_name
  alerts_enabled                = var.alerts_enabled
  notification_channels         = var.notification_channels
  enable_uptime_check           = var.enable_uptime_check

  depends_on = [module.project_services]
}

# Mode/environment invariants mirrored from app/core/config.py so a bad tfvars fails at plan
# time instead of crash-looping the service at startup.
resource "terraform_data" "mode_guard" {
  input = "${var.environment}/${var.mode}/${var.production_enabled}"

  lifecycle {
    precondition {
      condition     = !(var.environment == "production" && var.mode == "MOCK")
      error_message = "MOCK mode is not allowed in the production environment."
    }
    precondition {
      condition     = var.mode != "PRODUCTION" || (var.environment == "production" && var.production_enabled)
      error_message = "PRODUCTION mode requires environment=production and production_enabled=true."
    }
    precondition {
      condition     = !var.production_enabled || var.environment == "production"
      error_message = "production_enabled may only be true in the production environment."
    }
    precondition {
      condition     = var.mode != "PILOT" || try(var.app_env["ORCA_PILOT_ORGANIZER_ALLOWLIST"], "") != ""
      error_message = "PILOT mode requires app_env.ORCA_PILOT_ORGANIZER_ALLOWLIST."
    }
    precondition {
      condition     = !local.phone_ringcentral || can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/.+@sha256:[0-9a-f]{64}$", var.phone_agent_image))
      error_message = "phone_provider = \"ringcentral\" requires phone_agent_image pinned by digest (REGION-docker.pkg.dev/...@sha256:...)."
    }
    precondition {
      condition = !local.phone_twilio || (
        can(regex("^AC[0-9a-f]{32}$", try(var.app_env["ORCA_TWILIO_ACCOUNT_SID"], ""))) &&
        can(regex("^\\+[1-9][0-9]{7,14}$", try(var.app_env["ORCA_TWILIO_FROM_NUMBER"], "")))
      )
      error_message = "phone_provider = \"twilio\" requires app_env.ORCA_TWILIO_ACCOUNT_SID (AC...) and ORCA_TWILIO_FROM_NUMBER (E.164)."
    }
  }
}
