# Background execution plumbing:
#   * Cloud Tasks queue → POST /internal/tasks/run-job (tasks are created by the app with an
#     OIDC token for the tasks-invoker SA; the DB processing_jobs row is the source of truth).
#   * Cloud Scheduler → /internal/scheduler/{reconcile,renew-subscriptions,retention} (OIDC).
#   * Cloud Run Job running `alembic upgrade head` (migrations NEVER run at app startup).

locals {
  scheduler_jobs = {
    reconcile = {
      schedule    = var.reconcile_schedule
      path        = "/internal/scheduler/reconcile"
      description = "Re-dispatch due/expired jobs, infer meeting end, poll transcripts."
    }
    renew-subscriptions = {
      schedule    = var.renew_subscriptions_schedule
      path        = "/internal/scheduler/renew-subscriptions"
      description = "Renew Calendar watch channels and Workspace Events subscriptions."
    }
    retention = {
      schedule    = var.retention_schedule
      path        = "/internal/scheduler/retention"
      description = "Apply data-retention policy (transcripts, summaries, audit)."
    }
  }
}

resource "google_cloud_tasks_queue" "jobs" {
  project  = var.project_id
  name     = var.queue_name
  location = var.region

  rate_limits {
    max_dispatches_per_second = var.queue_max_dispatches_per_second
    max_concurrent_dispatches = var.queue_max_concurrent_dispatches
  }

  # Cloud Tasks retries cover transport failures; business retries/backoff are owned by the
  # app (processing_jobs) and the reconcile sweep, so attempts here stay modest.
  retry_config {
    max_attempts       = var.queue_max_attempts
    min_backoff        = "10s"
    max_backoff        = "300s"
    max_doublings      = 4
    max_retry_duration = "3600s"
  }

  stackdriver_logging_config {
    sampling_ratio = var.queue_log_sampling_ratio
  }
}

# Only the runtime SA may enqueue, and only on this queue.
resource "google_cloud_tasks_queue_iam_member" "runtime_enqueuer" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_tasks_queue.jobs.name
  role     = "roles/cloudtasks.enqueuer"
  member   = "serviceAccount:${var.runtime_service_account_email}"
}

# Read access lets the app/operators inspect queue state (no task deletion rights).
resource "google_cloud_tasks_queue_iam_member" "runtime_viewer" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_tasks_queue.jobs.name
  role     = "roles/cloudtasks.viewer"
  member   = "serviceAccount:${var.runtime_service_account_email}"
}

resource "google_cloud_scheduler_job" "this" {
  for_each = local.scheduler_jobs

  project          = var.project_id
  region           = var.region
  name             = "${var.name_prefix}-${each.key}"
  description      = each.value.description
  schedule         = each.value.schedule
  time_zone        = var.scheduler_time_zone
  attempt_deadline = "320s"
  paused           = var.scheduler_paused

  retry_config {
    retry_count          = 1
    min_backoff_duration = "30s"
    max_backoff_duration = "120s"
  }

  http_target {
    http_method = "POST"
    uri         = "${trimsuffix(var.service_base_url, "/")}${each.value.path}"
    headers = {
      "Content-Type" = "application/json"
    }
    body = base64encode("{}")

    oidc_token {
      service_account_email = var.scheduler_service_account_email
      audience              = var.oidc_audience
    }
  }
}

resource "google_cloud_run_v2_job" "migrate" {
  project             = var.project_id
  name                = "${var.service_name}-migrate"
  location            = var.region
  deletion_protection = var.deletion_protection
  labels              = var.labels

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = var.migrations_service_account_email
      max_retries     = 0 # a failed migration needs a human, never an automatic retry
      timeout         = "900s"

      dynamic "volumes" {
        for_each = var.cloudsql_connection_name != "" ? [1] : []
        content {
          name = "cloudsql"
          cloud_sql_instance {
            instances = [var.cloudsql_connection_name]
          }
        }
      }

      containers {
        image   = var.image
        command = ["alembic"]
        args    = ["upgrade", "head"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = var.migration_env
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = var.migration_secret_env
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value.secret
                version = env.value.version
              }
            }
          }
        }

        dynamic "volume_mounts" {
          for_each = var.cloudsql_connection_name != "" ? [1] : []
          content {
            name       = "cloudsql"
            mount_path = "/cloudsql"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image, # rolled by CI before each deploy
      client,
      client_version,
    ]
  }
}
