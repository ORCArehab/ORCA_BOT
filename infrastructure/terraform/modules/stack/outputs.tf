output "service_name" {
  description = "Cloud Run service name."
  value       = module.service.name
}

output "service_uri" {
  description = "URL assigned by Cloud Run."
  value       = module.service.uri
}

output "public_base_url" {
  description = "ORCA_PUBLIC_BASE_URL configured on the service."
  value       = local.public_base_url
}

output "service_accounts" {
  description = "Service account emails by role."
  value       = module.iam.emails
}

output "workload_identity_provider" {
  description = "Value for the GitHub environment variable GCP_WORKLOAD_IDENTITY_PROVIDER."
  value       = module.iam.workload_identity_provider
}

output "artifact_registry_repository" {
  description = "Docker repository path REGION-docker.pkg.dev/PROJECT/REPO."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "secret_ids" {
  description = "Secret containers created (add versions out-of-band)."
  value       = module.secrets.secret_ids
}

output "workspace_events_topic" {
  description = "ORCA_WORKSPACE_EVENTS_TOPIC."
  value       = module.events.topic_id
}

output "dead_letter_subscription" {
  description = "DLQ pull subscription for inspection."
  value       = module.events.dead_letter_subscription_name
}

output "tasks_queue" {
  description = "Cloud Tasks queue name."
  value       = module.jobs.queue_name
}

output "migration_job_name" {
  description = "Cloud Run Job running migrations."
  value       = module.jobs.migration_job_name
}

output "scheduler_jobs" {
  description = "Cloud Scheduler job names."
  value       = module.jobs.scheduler_job_names
}

output "service_env" {
  description = "Non-secret env vars set on the service (for review)."
  value       = local.service_env
}

output "transcription_bucket" {
  description = "Private bucket for phone dial-in audio + Speech-to-Text results (null when disabled)."
  value       = var.enable_phone_dialin ? google_storage_bucket.transcription[0].name : null
}

output "phone_agent_service_account" {
  description = "RingCentral phone agent identity (null unless phone_provider = ringcentral)."
  value       = try(module.phone_agent[0].service_account_email, null)
}
