# Google Workspace Events (Meet) delivery:
#   Workspace Events API → Pub/Sub topic → authenticated PUSH subscription (OIDC token for the
#   pubsub-pusher SA, audience = ORCA_PUSH_AUTH_AUDIENCE) → POST /webhooks/workspace-events.
#   Undeliverable messages go to a dead-letter topic with a pull subscription for inspection.

locals {
  pubsub_service_agent = "serviceAccount:service-${var.project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

resource "google_pubsub_topic" "workspace_events" {
  project                    = var.project_id
  name                       = "${var.name_prefix}-workspace-events"
  labels                     = var.labels
  message_retention_duration = "86400s"

  message_storage_policy {
    allowed_persistence_regions = [var.region]
  }
}

resource "google_pubsub_topic" "dead_letter" {
  project = var.project_id
  name    = "${var.name_prefix}-workspace-events-dlq"
  labels  = var.labels

  message_storage_policy {
    allowed_persistence_regions = [var.region]
  }
}

resource "google_pubsub_subscription" "push" {
  project = var.project_id
  name    = "${var.name_prefix}-workspace-events-push"
  topic   = google_pubsub_topic.workspace_events.id
  labels  = var.labels

  ack_deadline_seconds       = var.ack_deadline_seconds
  message_retention_duration = "604800s" # 7 days
  retain_acked_messages      = false

  expiration_policy {
    ttl = "" # never expire
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.dead_letter.id
    max_delivery_attempts = var.max_delivery_attempts
  }

  push_config {
    push_endpoint = "${trimsuffix(var.service_base_url, "/")}/webhooks/workspace-events"

    oidc_token {
      service_account_email = var.push_service_account_email
      audience              = var.oidc_audience
    }

    attributes = {
      x-goog-version = "v1"
    }
  }
}

resource "google_pubsub_subscription" "dead_letter_pull" {
  project = var.project_id
  name    = "${var.name_prefix}-workspace-events-dlq-pull"
  topic   = google_pubsub_topic.dead_letter.id
  labels  = var.labels

  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"

  expiration_policy {
    ttl = ""
  }
}

# Google Meet's event delivery identity must be able to publish to the topic.
resource "google_pubsub_topic_iam_member" "meet_event_push_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.workspace_events.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:meet-api-event-push@system.gserviceaccount.com"
}

# Dead-lettering requires the Pub/Sub service agent to publish to the DLQ topic and to
# subscribe (ack forwarded messages) on the source subscription.
resource "google_pubsub_topic_iam_member" "dlq_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.dead_letter.name
  role    = "roles/pubsub.publisher"
  member  = local.pubsub_service_agent
}

resource "google_pubsub_subscription_iam_member" "dlq_source_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.push.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}
