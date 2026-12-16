output "queue_name" {
  description = "Cloud Tasks queue short name."
  value       = google_cloud_tasks_queue.jobs.name
}

output "queue_id" {
  description = "Cloud Tasks queue resource id."
  value       = google_cloud_tasks_queue.jobs.id
}

output "scheduler_job_names" {
  description = "Cloud Scheduler job names."
  value       = { for k, j in google_cloud_scheduler_job.this : k => j.name }
}

output "migration_job_name" {
  description = "Cloud Run Job running alembic upgrade head."
  value       = google_cloud_run_v2_job.migrate.name
}
