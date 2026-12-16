# Log-based metrics + alert policies + optional uptime check.
# The job-failure log filter is a PLACEHOLDER until the structured log fields emitted by the
# job runner (app/workers, Agent 1) are final; override var.job_failure_log_filter if needed.

locals {
  job_failure_filter = coalesce(var.job_failure_log_filter, join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${var.service_name}\"",
    "severity>=ERROR",
    "jsonPayload.job_type:*",
  ]))
}

resource "google_logging_metric" "job_failures" {
  project     = var.project_id
  name        = "${var.name_prefix}-job-failures"
  description = "ORCA AI processing job failures (ERROR logs carrying a job_type field)."
  filter      = local.job_failure_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
    labels {
      key         = "job_type"
      value_type  = "STRING"
      description = "Processing job type"
    }
  }

  label_extractors = {
    job_type = "EXTRACT(jsonPayload.job_type)"
  }
}

resource "google_logging_metric" "migration_failures" {
  project     = var.project_id
  name        = "${var.name_prefix}-migration-failures"
  description = "Errors logged by the database migration Cloud Run Job."
  filter = join(" AND ", [
    "resource.type=\"cloud_run_job\"",
    "resource.labels.job_name=\"${var.migration_job_name}\"",
    "severity>=ERROR",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

# Gmail has no idempotency key: SENDING rows older than the lease are NOT resent; the app logs
# event=stale_sending_delivery (WARNING) and audits DELIVERY_FAILED with
# reason=DELIVERY_UNCONFIRMED. Either signal needs operator review (docs/DEPLOYMENT.md).
resource "google_logging_metric" "delivery_unconfirmed" {
  project     = var.project_id
  name        = "${var.name_prefix}-delivery-unconfirmed"
  description = "Deliveries stuck in SENDING (unconfirmed email/Chat sends) needing operator review."
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${var.service_name}\"",
    "(jsonPayload.event=\"stale_sending_delivery\" OR jsonPayload.audit_details.reason=\"DELIVERY_UNCONFIRMED\")",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "delivery_unconfirmed" {
  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI unconfirmed deliveries (operator review)"
  combiner     = "OR"
  enabled      = var.alerts_enabled

  conditions {
    display_name = "stale_sending_delivery / DELIVERY_UNCONFIRMED > 0"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.delivery_unconfirmed.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "600s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = var.notification_channels
  documentation {
    content   = "A delivery stayed in SENDING past the lease and was NOT resent. Check the recipient mailbox / Chat space before any manual resend. Runbook: docs/DEPLOYMENT.md#replay-failed-jobs."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "job_failures" {
  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI job failures"
  combiner     = "OR"
  enabled      = var.alerts_enabled

  conditions {
    display_name = "Job failures > 0 in 10 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.job_failures.name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.job_failure_threshold
      duration        = "0s"
      aggregations {
        alignment_period   = "600s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = var.notification_channels
  documentation {
    content   = "Processing jobs are failing. Runbook: docs/DEPLOYMENT.md#replay-failed-jobs. Never paste transcript content into incident channels."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "server_errors" {
  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI 5xx responses"
  combiner     = "OR"
  enabled      = var.alerts_enabled

  conditions {
    display_name = "5xx count above threshold (5 min)"
    condition_threshold {
      filter          = "metric.type=\"run.googleapis.com/request_count\" AND resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.service_name}\" AND metric.labels.response_code_class=\"5xx\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.server_error_threshold
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = var.notification_channels
  documentation {
    content   = "Elevated 5xx from ORCA AI. Check revision health; roll back with scripts/deploy/rollback.sh (docs/DEPLOYMENT.md#rollback)."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "dead_letters" {
  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI Workspace Events dead letters"
  combiner     = "OR"
  enabled      = var.alerts_enabled

  conditions {
    display_name = "Undelivered messages in DLQ"
    condition_threshold {
      filter          = "metric.type=\"pubsub.googleapis.com/subscription/num_undelivered_messages\" AND resource.type=\"pubsub_subscription\" AND resource.labels.subscription_id=\"${var.dead_letter_subscription_name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "300s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  notification_channels = var.notification_channels
  documentation {
    content   = "Meet events failed delivery to /webhooks/workspace-events. Inspect the DLQ pull subscription; reconcile recovers meeting state (docs/DEPLOYMENT.md)."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "migration_failures" {
  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI migration job errors"
  combiner     = "OR"
  enabled      = var.alerts_enabled

  conditions {
    display_name = "Migration errors"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.migration_failures.name}\" AND resource.type=\"cloud_run_job\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = var.notification_channels
}

resource "google_monitoring_uptime_check_config" "healthz" {
  count = var.enable_uptime_check ? 1 : 0

  project      = var.project_id
  display_name = "[${var.environment}] ORCA AI /healthz"
  timeout      = "10s"
  period       = "300s"

  http_check {
    path         = "/healthz"
    port         = 443
    use_ssl      = true
    validate_ssl = true
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = var.service_host
    }
  }
}
