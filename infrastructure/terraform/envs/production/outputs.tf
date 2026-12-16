output "service_name" {
  description = "Cloud Run service name."
  value       = module.orca.service_name
}

output "public_base_url" {
  description = "ORCA_PUBLIC_BASE_URL."
  value       = module.orca.public_base_url
}

output "service_accounts" {
  description = "Service account emails."
  value       = module.orca.service_accounts
}

output "workload_identity_provider" {
  description = "GitHub environment variable GCP_WORKLOAD_IDENTITY_PROVIDER."
  value       = module.orca.workload_identity_provider
}

output "artifact_registry_repository" {
  description = "Docker repository path."
  value       = module.orca.artifact_registry_repository
}

output "secret_ids" {
  description = "Secret containers to populate out-of-band."
  value       = module.orca.secret_ids
}

output "workspace_events_topic" {
  description = "Pub/Sub topic for Workspace Events subscriptions."
  value       = module.orca.workspace_events_topic
}

output "tasks_queue" {
  description = "Cloud Tasks queue."
  value       = module.orca.tasks_queue
}

output "migration_job_name" {
  description = "Migration Cloud Run Job."
  value       = module.orca.migration_job_name
}

output "service_env" {
  description = "Non-secret service env vars."
  value       = module.orca.service_env
}
