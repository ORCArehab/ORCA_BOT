variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "zone" {
  description = "Compute Engine zone for the phone-agent VM."
  type        = string
}

variable "name_prefix" {
  type = string
}

variable "labels" {
  type    = map(string)
  default = {}
}

variable "image" {
  description = "Phone-agent container image (Artifact Registry), e.g. us-west1-docker.pkg.dev/<p>/<repo>/phone-agent@sha256:..."
  type        = string
}

variable "artifact_repository_id" {
  type = string
}

variable "machine_type" {
  type    = string
  default = "e2-small"
}

variable "runtime_service_account_email" {
  description = "Cloud Run runtime identity: the only publisher of dial orders."
  type        = string
}

variable "sip_secret_id" {
  description = "Secret Manager secret id holding the RingCentral SIP device credentials JSON."
  type        = string
}

variable "transcription_bucket" {
  type = string
}

variable "events_url" {
  description = "https://<app>/webhooks/ringcentral/events"
  type        = string
}

variable "events_audience" {
  description = "OIDC audience the app verifies (ORCA_PUSH_AUTH_AUDIENCE)."
  type        = string
}

variable "allowed_prefixes" {
  type    = string
  default = "+1"
}

variable "max_concurrent_calls" {
  type    = number
  default = 2
}

variable "tts_voice" {
  type    = string
  default = "en-US-Neural2-F"
}

variable "subnet_cidr" {
  type    = string
  default = "10.60.0.0/28"
}

variable "allow_iap_ssh" {
  description = "Allow SSH only through Identity-Aware Proxy (35.235.240.0/20). Off by default."
  type        = bool
  default     = false
}
