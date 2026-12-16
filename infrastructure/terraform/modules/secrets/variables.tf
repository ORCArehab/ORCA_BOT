variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "region" {
  description = "Single replication region for secret payloads (data residency)."
  type        = string
}

variable "name_prefix" {
  description = "Prefix for secret ids, e.g. orca-ai-stg."
  type        = string
}

variable "secrets" {
  description = "Map of secret short name => purpose description. Containers only, no values."
  type        = map(string)
  validation {
    condition     = alltrue([for k in keys(var.secrets) : can(regex("^[a-z][a-z0-9-]{1,40}$", k))])
    error_message = "Secret short names must be lowercase letters, digits and hyphens."
  }
}

variable "labels" {
  description = "Labels applied to every secret."
  type        = map(string)
  default     = {}
}
