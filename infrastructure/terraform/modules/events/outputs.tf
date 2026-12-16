output "topic_id" {
  description = "Workspace Events topic (projects/P/topics/T) for ORCA_WORKSPACE_EVENTS_TOPIC."
  value       = google_pubsub_topic.workspace_events.id
}

output "dead_letter_topic_id" {
  description = "Dead-letter topic id."
  value       = google_pubsub_topic.dead_letter.id
}

output "push_subscription_name" {
  description = "Push subscription name."
  value       = google_pubsub_subscription.push.name
}

output "dead_letter_subscription_name" {
  description = "Pull subscription on the dead-letter topic (for inspection/replay)."
  value       = google_pubsub_subscription.dead_letter_pull.name
}
