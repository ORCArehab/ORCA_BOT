output "emails" {
  description = "Service account emails keyed by role (runtime, tasks_invoker, scheduler, pubsub_pusher, migrations, deployer)."
  value       = { for k, sa in google_service_account.this : k => sa.email }
}

output "ids" {
  description = "Service account resource ids keyed by role."
  value       = { for k, sa in google_service_account.this : k => sa.name }
}

output "workload_identity_provider" {
  description = "Full WIF provider resource name for google-github-actions/auth (null if CI disabled)."
  value       = var.enable_ci_deployer ? google_iam_workload_identity_pool_provider.github[0].name : null
}
