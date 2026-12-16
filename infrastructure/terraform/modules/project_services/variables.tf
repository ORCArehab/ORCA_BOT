variable "project_id" {
  description = "GCP project ID hosting ORCA AI."
  type        = string
}

variable "enable_vertex_ai" {
  description = "Enable the Vertex AI API (only when Gemini on Vertex is an approved provider)."
  type        = bool
  default     = false
}

variable "additional_services" {
  description = "Extra service names to enable (e.g. cloudtrace.googleapis.com)."
  type        = list(string)
  default     = []
}
