variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "environment" {
  description = "Environment name for display names."
  type        = string
}

variable "name_prefix" {
  description = "Resource prefix."
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name."
  type        = string
}

variable "service_host" {
  description = "Service hostname (no scheme) for the uptime check."
  type        = string
}

variable "migration_job_name" {
  description = "Migration Cloud Run Job name."
  type        = string
}

variable "dead_letter_subscription_name" {
  description = "DLQ pull subscription name."
  type        = string
}

variable "job_failure_log_filter" {
  description = "Override for the job-failure log filter (null = default placeholder)."
  type        = string
  default     = null
}

variable "job_failure_threshold" {
  description = "Alert when more than this many job failures occur in 10 minutes."
  type        = number
  default     = 0
}

variable "server_error_threshold" {
  description = "Alert when more than this many 5xx responses occur in 5 minutes."
  type        = number
  default     = 5
}

variable "alerts_enabled" {
  description = "Enable alert policies (keep false until notification channels exist)."
  type        = bool
  default     = false
}

variable "notification_channels" {
  description = "Monitoring notification channel ids (created outside Terraform)."
  type        = list(string)
  default     = []
}

variable "enable_uptime_check" {
  description = "Create an uptime check on /healthz (adds a small amount of request traffic)."
  type        = bool
  default     = false
}
