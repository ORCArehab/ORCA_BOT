# Enables the Google APIs ORCA AI depends on. disable_on_destroy=false so that removing this
# module never switches off an API other workloads in a shared project may rely on.

locals {
  core_services = [
    "run.googleapis.com",
    "cloudtasks.googleapis.com",
    "cloudscheduler.googleapis.com",
    "pubsub.googleapis.com",
    "secretmanager.googleapis.com",
    "sqladmin.googleapis.com",
    "artifactregistry.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    # Google Workspace APIs used by the bot user / Chat app.
    "calendar-json.googleapis.com",
    "meet.googleapis.com",
    "workspaceevents.googleapis.com",
    "docs.googleapis.com",
    "drive.googleapis.com",
    "gmail.googleapis.com",
    "chat.googleapis.com",
  ]
  optional_services = var.enable_vertex_ai ? ["aiplatform.googleapis.com"] : []
  services          = toset(concat(local.core_services, local.optional_services, var.additional_services))
}

resource "google_project_service" "this" {
  for_each = local.services

  project                    = var.project_id
  service                    = each.value
  disable_on_destroy         = false
  disable_dependent_services = false
}
