variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "region" {
  description = "Cloud Run region."
  type        = string
}

variable "service_name" {
  description = "Cloud Run service name."
  type        = string
}

variable "image" {
  description = "Initial container image (CI rolls new images; Terraform ignores later drift)."
  type        = string
}

variable "service_account_email" {
  description = "Dedicated runtime service account email."
  type        = string
}

variable "min_instances" {
  description = "Minimum instances (0 = scale to zero, no idle cost)."
  type        = number
  default     = 0
  validation {
    condition     = var.min_instances >= 0 && var.min_instances <= 2
    error_message = "min_instances must be 0-2."
  }
}

variable "max_instances" {
  description = "Maximum instances. Keep small: bounds cost and DB connections (pool_size+overflow per instance)."
  type        = number
  default     = 3
  validation {
    condition     = var.max_instances >= 1 && var.max_instances <= 20
    error_message = "max_instances must be 1-20."
  }
}

variable "concurrency" {
  description = "Max concurrent requests per instance."
  type        = number
  default     = 20
  validation {
    condition     = var.concurrency >= 1 && var.concurrency <= 1000
    error_message = "concurrency must be 1-1000."
  }
}

variable "cpu" {
  description = "vCPU limit per instance."
  type        = string
  default     = "1"
}

variable "memory" {
  description = "Memory limit per instance."
  type        = string
  default     = "512Mi"
}

variable "request_timeout_seconds" {
  description = "Request timeout. Long enough for an ANALYZE_MEETING job run via Cloud Tasks."
  type        = number
  default     = 900
  validation {
    condition     = var.request_timeout_seconds >= 60 && var.request_timeout_seconds <= 3600
    error_message = "request_timeout_seconds must be 60-3600."
  }
}

variable "env" {
  description = "Plain environment variables (non-secret ORCA_* settings)."
  type        = map(string)
  default     = {}
}

variable "secret_env" {
  description = "Env vars sourced from Secret Manager: NAME => { secret = secret_id, version = \"latest\" | number }."
  type = map(object({
    secret  = string
    version = string
  }))
  default = {}
}

variable "cloudsql_connection_name" {
  description = "EXISTING Cloud SQL instance connection name PROJECT:REGION:INSTANCE (empty = none)."
  type        = string
  default     = ""
  validation {
    condition     = var.cloudsql_connection_name == "" || can(regex("^[a-z0-9-:.]+:[a-z0-9-]+:[a-z0-9-]+$", var.cloudsql_connection_name))
    error_message = "cloudsql_connection_name must look like PROJECT:REGION:INSTANCE."
  }
}

variable "create_database" {
  description = "Create the application database on the existing instance (users are created manually)."
  type        = bool
  default     = false
}

variable "cloudsql_instance_name" {
  description = "Existing Cloud SQL instance NAME (needed only when create_database = true)."
  type        = string
  default     = ""
}

variable "database_name" {
  description = "Database name on the existing instance."
  type        = string
  default     = "orca_ai"
}

variable "invoker_members" {
  description = "IAM members granted roles/run.invoker (OIDC caller service accounts)."
  type        = list(string)
  default     = []
}

variable "allow_unauthenticated" {
  description = "Serve unauthenticated requests (invoker_iam_disabled; required for Calendar push + Chat; app authenticates every route)."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Protect the service from terraform destroy."
  type        = bool
  default     = true
}

variable "labels" {
  description = "Resource labels."
  type        = map(string)
  default     = {}
}
