variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "project_number" {
  description = "GCP project number (Pub/Sub service agent identity)."
  type        = string
}

variable "region" {
  description = "Allowed message persistence region."
  type        = string
}

variable "name_prefix" {
  description = "Resource prefix, e.g. orca-ai-stg."
  type        = string
}

variable "service_base_url" {
  description = "Public https base URL of the Cloud Run service."
  type        = string
  validation {
    condition     = startswith(var.service_base_url, "https://")
    error_message = "Push endpoints must be https."
  }
}

variable "oidc_audience" {
  description = "OIDC audience verified by the app (ORCA_PUSH_AUTH_AUDIENCE)."
  type        = string
}

variable "push_service_account_email" {
  description = "SA whose OIDC token Pub/Sub attaches to push requests (ORCA_PUBSUB_PUSH_SERVICE_ACCOUNT)."
  type        = string
}

variable "ack_deadline_seconds" {
  description = "Push ack deadline. The handler only records + enqueues, so this can be short."
  type        = number
  default     = 60
  validation {
    condition     = var.ack_deadline_seconds >= 10 && var.ack_deadline_seconds <= 600
    error_message = "ack_deadline_seconds must be 10-600."
  }
}

variable "max_delivery_attempts" {
  description = "Delivery attempts before dead-lettering (5-100)."
  type        = number
  default     = 10
  validation {
    condition     = var.max_delivery_attempts >= 5 && var.max_delivery_attempts <= 100
    error_message = "max_delivery_attempts must be 5-100."
  }
}

variable "labels" {
  description = "Resource labels."
  type        = map(string)
  default     = {}
}
