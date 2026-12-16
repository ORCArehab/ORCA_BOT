# RingCentral phone agent: one small VM that registers as the bot's RingEX SIP device and
# joins Google Meet calls by phone (docs/PHONE_DIALIN.md).
#
# Network: a dedicated VPC with NO ingress rules (implied deny). The agent pulls dial
# orders from Pub/Sub and reaches RingCentral (SIP/TLS, SRTP) and Google APIs outbound only.
# A public IP is attached because SIP media needs a routable address; nothing listens on it
# (the health endpoint binds to 127.0.0.1).
#
# Identity: a dedicated service account that can only read the SIP secret, pull its
# subscription, create objects under audio/rc/ in the transcription bucket, pull its image,
# and write logs/metrics.

locals {
  agent_name = "${var.name_prefix}-phone-agent"
}

resource "google_service_account" "agent" {
  project      = var.project_id
  account_id   = substr(local.agent_name, 0, 30)
  display_name = "ORCA AI phone agent (RingCentral SIP device)"
}

# ---------------------------------------------------------------- dial orders
resource "google_pubsub_topic" "commands" {
  project                    = var.project_id
  name                       = "${var.name_prefix}-phone-commands"
  labels                     = var.labels
  message_retention_duration = "600s"
}

resource "google_pubsub_subscription" "agent" {
  project = var.project_id
  name    = "${var.name_prefix}-phone-agent"
  topic   = google_pubsub_topic.commands.id
  labels  = var.labels

  ack_deadline_seconds         = 60
  message_retention_duration   = "600s" # orders expire after 5 minutes anyway
  enable_exactly_once_delivery = true   # the agent acks before dialing: at most once
  enable_message_ordering      = false
  retain_acked_messages        = false
  expiration_policy {
    ttl = "" # never expire
  }
  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "60s"
  }
}

resource "google_pubsub_topic_iam_member" "runtime_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.commands.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${var.runtime_service_account_email}"
}

resource "google_pubsub_subscription_iam_member" "agent_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.agent.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.agent.email}"
}

# ---------------------------------------------------------------- agent grants
resource "google_secret_manager_secret_iam_member" "agent_sip" {
  project   = var.project_id
  secret_id = var.sip_secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_storage_bucket_iam_member" "agent_audio_creator" {
  bucket = var.transcription_bucket
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.agent.email}"
  condition {
    title       = "phone-agent-audio-only"
    description = "Create objects under audio/rc/ only"
    expression  = "resource.name.startsWith(\"projects/_/buckets/${var.transcription_bucket}/objects/audio/rc/\")"
  }
}

resource "google_artifact_registry_repository_iam_member" "agent_reader" {
  project    = var.project_id
  location   = var.region
  repository = var.artifact_repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_project_iam_member" "agent_project" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.agent.email}"
}

# ---------------------------------------------------------------- network
resource "google_compute_network" "agent" {
  project                 = var.project_id
  name                    = local.agent_name
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "agent" {
  project                  = var.project_id
  name                     = local.agent_name
  region                   = var.region
  network                  = google_compute_network.agent.id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_firewall" "iap_ssh" {
  count = var.allow_iap_ssh ? 1 : 0

  project       = var.project_id
  name          = "${local.agent_name}-iap-ssh"
  network       = google_compute_network.agent.name
  direction     = "INGRESS"
  source_ranges = ["35.235.240.0/20"]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

# ---------------------------------------------------------------- VM
locals {
  registry_host = "${var.region}-docker.pkg.dev"
  agent_env = join("\n", [for k, v in {
    COMMAND_SUBSCRIPTION = google_pubsub_subscription.agent.id
    EVENTS_URL           = var.events_url
    EVENTS_AUDIENCE      = var.events_audience
    TRANSCRIPTION_BUCKET = var.transcription_bucket
    SIP_SECRET_NAME      = "projects/${var.project_id}/secrets/${var.sip_secret_id}/versions/latest"
    ALLOWED_PREFIXES     = var.allowed_prefixes
    MAX_CONCURRENT_CALLS = tostring(var.max_concurrent_calls)
    TTS_VOICE            = var.tts_voice
    RECORDING_DIR        = "/var/lib/orca-phone/calls"
  } : "${k}=${v}"])

  cloud_init = <<-EOT
    #cloud-config
    write_files:
    - path: /etc/orca-phone-agent.env
      permissions: "0600"
      content: |
        ${indent(4, local.agent_env)}
    - path: /etc/systemd/system/orca-phone-agent.service
      permissions: "0644"
      content: |
        [Unit]
        Description=ORCA AI phone agent
        Wants=network-online.target
        After=network-online.target docker.service
        [Service]
        Environment=HOME=/home/orca-phone
        ExecStartPre=/usr/bin/docker-credential-gcr configure-docker --registries ${local.registry_host}
        ExecStartPre=-/usr/bin/docker rm -f orca-phone-agent
        ExecStart=/usr/bin/docker run --rm --name orca-phone-agent --network host --log-driver=gcplogs --read-only --tmpfs /tmp -v /var/lib/orca-phone:/var/lib/orca-phone --env-file /etc/orca-phone-agent.env ${var.image}
        ExecStop=/usr/bin/docker stop -t 75 orca-phone-agent
        TimeoutStopSec=90
        Restart=always
        RestartSec=10
    runcmd:
    - mkdir -p /home/orca-phone /var/lib/orca-phone/calls
    - chown -R 1000:1000 /var/lib/orca-phone
    - chmod 0700 /var/lib/orca-phone /var/lib/orca-phone/calls
    - systemctl daemon-reload
    - systemctl start orca-phone-agent.service
  EOT
}

resource "google_compute_instance" "agent" {
  project      = var.project_id
  name         = local.agent_name
  zone         = var.zone
  machine_type = var.machine_type
  labels       = var.labels
  tags         = ["orca-phone-agent"]

  allow_stopping_for_update = true

  boot_disk {
    initialize_params {
      image = "cos-cloud/cos-stable"
      size  = 20
      type  = "pd-balanced"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.agent.id
    access_config {} # ephemeral public IP for SIP/RTP; no ingress firewall rules exist
  }

  service_account {
    email  = google_service_account.agent.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    user-data              = local.cloud_init
    google-logging-enabled = "true"
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "true"
  }

  depends_on = [
    google_secret_manager_secret_iam_member.agent_sip,
    google_pubsub_subscription_iam_member.agent_subscriber,
    google_artifact_registry_repository_iam_member.agent_reader,
  ]
}
