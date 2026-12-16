variable "project_id" {
  description = "GCP project ID for this environment."
  type        = string
}

variable "region" {
  description = "Primary region."
  type        = string
  default     = "us-central1"
}

variable "mode" {
  description = "ORCA_MODE for this environment."
  type        = string
}

variable "production_enabled" {
  description = "ORCA_PRODUCTION_ENABLED (production environment only)."
  type        = bool
  default     = false
}

variable "app_env" {
  description = "Additional non-secret ORCA_* settings."
  type        = map(string)
  default     = {}
}

variable "ai_key_secrets" {
  description = "AI providers needing API-key secret containers: openai, anthropic."
  type        = list(string)
  default     = []
}

variable "enable_vertex_ai" {
  description = "Enable Vertex AI (Gemini) for the runtime SA."
  type        = bool
  default     = false
}

variable "cloudsql_connection_name" {
  description = "EXISTING Cloud SQL instance connection name PROJECT:REGION:INSTANCE."
  type        = string
}

variable "cloudsql_project_id" {
  description = "Project of the Cloud SQL instance if different (null = same project)."
  type        = string
  default     = null
}

variable "cloudsql_instance_name" {
  description = "Instance name (only for create_database = true)."
  type        = string
  default     = ""
}

variable "create_database" {
  description = "Create the database on the existing instance."
  type        = bool
  default     = false
}

variable "database_name" {
  description = "Application database name."
  type        = string
}

variable "public_base_url" {
  description = "Custom domain base URL (null = run.app URL)."
  type        = string
  default     = null
}

variable "min_instances" {
  description = "Cloud Run min instances."
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Cloud Run max instances."
  type        = number
  default     = 3
}

variable "scheduler_time_zone" {
  description = "IANA time zone for scheduler jobs."
  type        = string
  default     = "Etc/UTC"
}

variable "scheduler_paused" {
  description = "Create scheduler jobs paused."
  type        = bool
  default     = true
}

variable "github_repository" {
  description = "OWNER/REPO allowed to deploy via WIF."
  type        = string
}

variable "alerts_enabled" {
  description = "Enable alert policies."
  type        = bool
  default     = false
}

variable "notification_channels" {
  description = "Monitoring notification channel ids."
  type        = list(string)
  default     = []
}

variable "enable_uptime_check" {
  description = "Uptime check on /healthz."
  type        = bool
  default     = false
}

variable "enable_phone_dialin" {
  description = "Phone dial-in transcriber (Twilio + Google Speech-to-Text). See docs/PHONE_DIALIN.md."
  type        = bool
  default     = false
}

variable "transcription_retention_days" {
  description = "Days before audio/transcription objects are deleted by the bucket lifecycle."
  type        = number
  default     = 7
}

variable "phone_provider" {
  description = "ringcentral (phone-agent VM + RingEX SIP device) or twilio."
  type        = string
  default     = "ringcentral"
}

variable "phone_agent_image" {
  description = "Phone-agent image pinned by digest (REGION-docker.pkg.dev/...@sha256:...)."
  type        = string
  default     = ""
}

variable "phone_agent_zone" {
  description = "Zone for the phone-agent VM, inside var.region."
  type        = string
  default     = "us-west1-b"
}
