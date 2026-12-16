variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "project_number" {
  description = "GCP project number (used for Google-managed service agent identities)."
  type        = string
}

variable "environment" {
  description = "Environment name (staging | production)."
  type        = string
}

variable "name_prefix" {
  description = "Short resource prefix, e.g. orca-ai-stg. Max 15 chars so SA ids stay <= 30."
  type        = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,14}$", var.name_prefix))
    error_message = "name_prefix must be 3-15 chars, lowercase letters, digits, hyphens."
  }
}

variable "grant_vertex_ai_user" {
  description = "Grant roles/aiplatform.user to the runtime SA (only if Vertex Gemini is approved)."
  type        = bool
  default     = false
}

variable "grant_pubsub_agent_token_creator" {
  description = "Grant the Pub/Sub service agent token creator on the push SA (legacy projects only)."
  type        = bool
  default     = false
}

variable "enable_ci_deployer" {
  description = "Create the Workload Identity pool/provider and deployer bindings for GitHub Actions."
  type        = bool
  default     = true
}

variable "github_repository" {
  description = "GitHub repository allowed to deploy, as OWNER/REPO."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must look like OWNER/REPO."
  }
}

variable "github_environment" {
  description = "GitHub Environment (with required reviewers) whose jobs may impersonate the deployer."
  type        = string
}
