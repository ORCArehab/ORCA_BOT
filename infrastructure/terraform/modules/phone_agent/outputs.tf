output "service_account_email" {
  value = google_service_account.agent.email
}

output "topic_id" {
  description = "projects/<p>/topics/<t> (ORCA_RINGCENTRAL_COMMAND_TOPIC)"
  value       = google_pubsub_topic.commands.id
}

output "instance_name" {
  value = google_compute_instance.agent.name
}
