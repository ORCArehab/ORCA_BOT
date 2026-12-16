variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "region" {
  description = "Region for the queue, scheduler jobs and migration job."
  type        = string
}

variable "name_prefix" {
  description = "Resource prefix, e.g. orca-ai-stg."
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name (migration job is named <service_name>-migrate)."
  type        = string
}

variable "service_base_url" {
  description = "Public base URL of the Cloud Run service (scheduler targets)."
  type        = string
  validation {
    condition     = startswith(var.service_base_url, "https://")
    error_message = "service_base_url must be https."
  }
}

variable "oidc_audience" {
  description = "OIDC audience expected by the app (ORCA_PUSH_AUTH_AUDIENCE)."
  type        = string
}

variable "queue_name" {
  description = "Cloud Tasks queue name (ORCA_TASKS_QUEUE)."
  type        = string
}

variable "queue_max_dispatches_per_second" {
  description = "Queue dispatch rate limit."
  type        = number
  default     = 5
}

variable "queue_max_concurrent_dispatches" {
  description = "Queue concurrency limit. Keep <= max_instances * concurrency and DB pool capacity."
  type        = number
  default     = 10
}

variable "queue_max_attempts" {
  description = "Cloud Tasks transport-level attempts per task."
  type        = number
  default     = 5
  validation {
    condition     = var.queue_max_attempts >= 1 && var.queue_max_attempts <= 20
    error_message = "queue_max_attempts must be 1-20."
  }
}

variable "queue_log_sampling_ratio" {
  description = "Fraction of task operations logged to Cloud Logging."
  type        = number
  default     = 1.0
}

variable "runtime_service_account_email" {
  description = "Runtime SA (gets cloudtasks.enqueuer on this queue)."
  type        = string
}

variable "scheduler_service_account_email" {
  description = "SA used in scheduler OIDC tokens (needs run.invoker on the service)."
  type        = string
}

variable "migrations_service_account_email" {
  description = "SA for the migration Cloud Run Job."
  type        = string
}

variable "reconcile_schedule" {
  description = "Cron for /internal/scheduler/reconcile."
  type        = string
  default     = "*/10 * * * *"
}

variable "renew_subscriptions_schedule" {
  description = "Cron for /internal/scheduler/renew-subscriptions."
  type        = string
  default     = "0 */6 * * *"
}

variable "retention_schedule" {
  description = "Cron for /internal/scheduler/retention."
  type        = string
  default     = "30 3 * * *"
}

variable "scheduler_time_zone" {
  description = "IANA time zone for scheduler crons."
  type        = string
  default     = "Etc/UTC"
}

variable "scheduler_paused" {
  description = "Create scheduler jobs paused (e.g. before the first successful deploy)."
  type        = bool
  default     = false
}

variable "image" {
  description = "Initial image for the migration job (CI updates it)."
  type        = string
}

variable "cloudsql_connection_name" {
  description = "Existing Cloud SQL instance connection name (empty = none)."
  type        = string
  default     = ""
}

variable "migration_env" {
  description = "Plain env vars for the migration job."
  type        = map(string)
  default     = {}
}

variable "migration_secret_env" {
  description = "Secret env vars for the migration job (e.g. ORCA_DATABASE_URL with the migrator user)."
  type = map(object({
    secret  = string
    version = string
  }))
  default = {}
}

variable "deletion_protection" {
  description = "Protect the migration job from terraform destroy."
  type        = bool
  default     = true
}

variable "labels" {
  description = "Resource labels."
  type        = map(string)
  default     = {}
}
