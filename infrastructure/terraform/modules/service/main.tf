# ORCA AI Cloud Run (v2) service.
#
# Ingress is ALL (public) on purpose: Google Calendar push notifications and Google Chat app
# events originate from Google's public infrastructure and cannot present Google-signed OIDC
# tokens for our audience / reach an internal-only ingress. Authentication is therefore done
# by the application on EVERY route (Calendar channel token + replay guard, Chat-issued bearer
# verification, OIDC audience + SA email checks for Pub/Sub/Tasks/Scheduler, Google ID token
# for /api). Because Calendar push cannot authenticate to Cloud Run IAM, the service must allow
# unauthenticated invocations (allow_unauthenticated=true) — see docs/GOOGLE_CLOUD_SETUP.md
# for the alternative split-service design that keeps internal routes IAM-protected.
#
# The container image is managed by CI (gcloud run deploy); Terraform ignores image drift.

locals {
  cloudsql_enabled = var.cloudsql_connection_name != ""
}

resource "google_cloud_run_v2_service" "this" {
  project  = var.project_id
  name     = var.service_name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"
  # Public without an allUsers binding (see "Public access" below).
  invoker_iam_disabled = var.allow_unauthenticated
  deletion_protection  = var.deletion_protection
  labels               = var.labels

  template {
    service_account                  = var.service_account_email
    timeout                          = "${var.request_timeout_seconds}s"
    max_instance_request_concurrency = var.concurrency
    labels                           = var.labels

    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    dynamic "volumes" {
      for_each = local.cloudsql_enabled ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [var.cloudsql_connection_name]
        }
      }
    }

    containers {
      image = var.image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = var.cpu
          memory = var.memory
        }
        cpu_idle          = true # CPU allocated only during request processing
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = var.env
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = var.secret_env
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
        for_each = local.cloudsql_enabled ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }

      startup_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        initial_delay_seconds = 0
        period_seconds        = 3
        timeout_seconds       = 2
        failure_threshold     = 20
      }

      liveness_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        period_seconds    = 30
        timeout_seconds   = 3
        failure_threshold = 3
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image, # rolled by CI
      client,
      client_version,
      traffic, # traffic splitting / rollback is operated with gcloud (docs/DEPLOYMENT.md)
      template[0].revision,
    ]
  }
}

# run.invoker for the OIDC identities (Cloud Tasks, Scheduler, Pub/Sub push).
resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = toset(var.invoker_members)

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.this.name
  role     = "roles/run.invoker"
  member   = each.value
}

# Public access (required for Calendar push + Chat app events, see header) is granted with
# `invoker_iam_disabled` on the service, not an `allUsers` run.invoker binding: the
# organization's domain-restricted-sharing policy (iam.allowedPolicyMemberDomains) rejects
# allUsers. Same reachability; the app authenticates every route itself.

# Optional: a dedicated database on the EXISTING shared Cloud SQL instance. Users/roles are
# created manually with SQL (docs/DATABASE.md) so that no password ever enters TF state.
resource "google_sql_database" "this" {
  count = var.create_database ? 1 : 0

  project  = var.project_id
  instance = var.cloudsql_instance_name
  name     = var.database_name

  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = var.cloudsql_instance_name != ""
      error_message = "create_database = true requires cloudsql_instance_name (existing instance)."
    }
  }
}
