# ---------------------------------------------------------------- project / environment
variable "project_id" {
  description = "GCP project ID hosting this environment (no default; never hardcoded)."
  type        = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project id."
  }
}

variable "region" {
  description = "Region for Cloud Run, Tasks, Scheduler, Artifact Registry, secrets replication."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment: staging | production."
  type        = string
  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "name_prefix" {
  description = "Short resource prefix (<= 15 chars), e.g. orca-ai-stg / orca-ai-prd."
  type        = string
}

variable "labels" {
  description = "Extra labels for all labelled resources."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------- application mode
variable "mode" {
  description = "ORCA_MODE: MOCK | READ_ONLY | PREVIEW | PILOT | PRODUCTION (see app/domain/modes.py)."
  type        = string
  default     = "READ_ONLY"
  validation {
    condition     = contains(["MOCK", "READ_ONLY", "PREVIEW", "PILOT", "PRODUCTION"], var.mode)
    error_message = "mode must be one of MOCK, READ_ONLY, PREVIEW, PILOT, PRODUCTION."
  }
}

variable "production_enabled" {
  description = "ORCA_PRODUCTION_ENABLED. Only meaningful with environment=production and mode=PRODUCTION."
  type        = bool
  default     = false
}

variable "log_level" {
  description = "ORCA_LOG_LEVEL."
  type        = string
  default     = "INFO"
}

variable "app_env" {
  description = "Additional non-secret ORCA_* settings (AI provider/model, allowlists, delivery flags...). Infra-derived keys always win."
  type        = map(string)
  default     = {}
  validation {
    condition = alltrue([
      for k in keys(var.app_env) : startswith(k, "ORCA_") && k != "ORCA_DATABASE_URL" && !startswith(k, "ORCA_LOCAL_SECRET__")
    ])
    error_message = "app_env keys must start with ORCA_; ORCA_DATABASE_URL and ORCA_LOCAL_SECRET__* are forbidden here."
  }
}

variable "ai_key_secrets" {
  description = "AI providers whose API-key secret containers to create (subset of [openai, anthropic]). Vertex uses the runtime SA, no key."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for p in var.ai_key_secrets : contains(["openai", "anthropic"], p)])
    error_message = "ai_key_secrets may only contain openai and anthropic."
  }
}

variable "enable_vertex_ai" {
  description = "Enable Vertex AI API and grant aiplatform.user to the runtime SA."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------- Cloud Run
variable "service_name" {
  description = "Cloud Run service name."
  type        = string
}

variable "public_base_url" {
  description = "Public base URL (custom domain). null = deterministic run.app URL."
  type        = string
  default     = null
}

variable "oidc_audience" {
  description = "OIDC audience for Pub/Sub/Tasks/Scheduler tokens. null = public_base_url."
  type        = string
  default     = null
}

variable "initial_image" {
  description = "Image used only at creation; CI deploys real images (Terraform ignores image drift)."
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "min_instances" {
  description = "Min instances (0 = scale to zero)."
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Max instances."
  type        = number
  default     = 3
}

variable "concurrency" {
  description = "Requests per instance."
  type        = number
  default     = 20
}

variable "cpu" {
  description = "vCPU per instance."
  type        = string
  default     = "1"
}

variable "memory" {
  description = "Memory per instance."
  type        = string
  default     = "512Mi"
}

variable "allow_unauthenticated" {
  description = "Public invoker (needed for Calendar push + Chat app; app-level auth on every route)."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Deletion protection for service and migration job."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------- database (EXISTING instance)
variable "cloudsql_connection_name" {
  description = "EXISTING shared Cloud SQL instance connection name PROJECT:REGION:INSTANCE."
  type        = string
  validation {
    condition     = length(split(":", var.cloudsql_connection_name)) >= 3
    error_message = "cloudsql_connection_name must look like PROJECT:REGION:INSTANCE."
  }
}

variable "cloudsql_project_id" {
  description = "Project of the shared Cloud SQL instance (null = parsed from the connection name; set it for domain-scoped project ids)."
  type        = string
  default     = null
}

variable "cloudsql_instance_name" {
  description = "Instance NAME (only needed when create_database = true)."
  type        = string
  default     = ""
}

variable "create_database" {
  description = "Create the application database on the existing instance. Default false (DBA creates it)."
  type        = bool
  default     = false
}

variable "database_name" {
  description = "Application database name."
  type        = string
  default     = "orca_ai"
}

variable "database_schema" {
  description = "ORCA_DATABASE_SCHEMA."
  type        = string
  default     = "orca_ai"
}

# ---------------------------------------------------------------- jobs
variable "queue_name" {
  description = "Cloud Tasks queue name (ORCA_TASKS_QUEUE). Queue names cannot be reused for ~7 days after deletion."
  type        = string
}

variable "scheduler_time_zone" {
  description = "IANA time zone for scheduler crons."
  type        = string
  default     = "Etc/UTC"
}

variable "scheduler_paused" {
  description = "Create scheduler jobs paused (recommended until the first real image is deployed)."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------- artifact registry
variable "artifact_repository_id" {
  description = "Artifact Registry Docker repository id."
  type        = string
  default     = "orca-ai"
}

variable "artifact_keep_count" {
  description = "Most recent image versions always kept (rollback window)."
  type        = number
  default     = 15
}

# ---------------------------------------------------------------- CI (GitHub WIF)
variable "enable_ci_deployer" {
  description = "Create Workload Identity Federation + deployer bindings."
  type        = bool
  default     = true
}

variable "github_repository" {
  description = "OWNER/REPO allowed to deploy."
  type        = string
}

variable "github_environment" {
  description = "GitHub Environment (with required reviewers) allowed to deploy."
  type        = string
}

# ---------------------------------------------------------------- monitoring
variable "alerts_enabled" {
  description = "Enable alert policies."
  type        = bool
  default     = false
}

variable "notification_channels" {
  description = "Notification channel ids for alerts."
  type        = list(string)
  default     = []
}

variable "enable_uptime_check" {
  description = "Uptime check on /healthz."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------- phone dial-in transcription
variable "enable_phone_dialin" {
  description = "Phone dial-in transcriber (RingCentral phone agent or Twilio, + Speech-to-Text): enables the APIs, creates the private transcription bucket, the provider's secret container and the grants. Requires verified BAAs before real meetings."
  type        = bool
  default     = false
}

variable "transcription_retention_days" {
  description = "Bucket lifecycle: delete audio/STT results after this many days (keep equal to ORCA_TRANSCRIPT_RETENTION_DAYS)."
  type        = number
  default     = 7
  validation {
    condition     = var.transcription_retention_days >= 1 && var.transcription_retention_days <= 30
    error_message = "transcription_retention_days must be between 1 and 30."
  }
}

variable "speech_location" {
  description = "Speech-to-Text v2 location (us | eu | global | a region supporting the model)."
  type        = string
  default     = "us"
}

variable "phone_provider" {
  description = "Carrier for the phone dial-in: ringcentral (phone-agent VM + RingEX SIP device) or twilio."
  type        = string
  default     = "ringcentral"
  validation {
    condition     = contains(["ringcentral", "twilio"], var.phone_provider)
    error_message = "phone_provider must be ringcentral or twilio."
  }
}

variable "phone_agent_image" {
  description = "RingCentral phone-agent container image, pinned by digest (built from phone-agent/)."
  type        = string
  default     = ""
}

variable "phone_agent_zone" {
  description = "Zone for the phone-agent VM (must be in var.region)."
  type        = string
  default     = "us-west1-b"
}

variable "phone_agent_machine_type" {
  type    = string
  default = "e2-small"
}
