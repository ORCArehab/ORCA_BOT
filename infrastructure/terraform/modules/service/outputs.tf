output "name" {
  description = "Cloud Run service name."
  value       = google_cloud_run_v2_service.this.name
}

output "uri" {
  description = "Service URL assigned by Cloud Run."
  value       = google_cloud_run_v2_service.this.uri
}

output "database_name" {
  description = "Database name (created here only if create_database = true)."
  value       = var.database_name
}
