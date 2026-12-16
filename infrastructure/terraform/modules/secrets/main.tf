# Secret Manager secret CONTAINERS only. Terraform never creates secret versions, so no
# secret value ever appears in Terraform code, plans or state. Values are added out-of-band
# by an authorised operator (see docs/GOOGLE_CLOUD_SETUP.md §Secrets).

resource "google_secret_manager_secret" "this" {
  for_each = var.secrets

  project   = var.project_id
  secret_id = "${var.name_prefix}-${each.key}"

  labels = merge(var.labels, { "orca-secret" = each.key })

  annotations = {
    purpose = each.value
  }

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
}
