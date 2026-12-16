output "job_failure_metric" {
  description = "Log-based metric name for job failures."
  value       = google_logging_metric.job_failures.name
}

output "alert_policy_ids" {
  description = "Alert policy resource names."
  value = {
    job_failures         = google_monitoring_alert_policy.job_failures.name
    server_errors        = google_monitoring_alert_policy.server_errors.name
    dead_letters         = google_monitoring_alert_policy.dead_letters.name
    migration_failures   = google_monitoring_alert_policy.migration_failures.name
    delivery_unconfirmed = google_monitoring_alert_policy.delivery_unconfirmed.name
  }
}
