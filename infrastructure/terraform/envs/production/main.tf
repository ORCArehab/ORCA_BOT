# ORCA AI — PRODUCTION. Plan-only from workstations. Apply only through an approved change
# window by a project owner; never from CI automatically.

module "orca" {
  source = "../../modules/stack"

  project_id         = var.project_id
  region             = var.region
  environment        = "production"
  name_prefix        = "orca-ai-prd"
  service_name       = "orca-ai"
  queue_name         = "orca-ai-prd-jobs"
  mode               = var.mode
  production_enabled = var.production_enabled
  app_env            = var.app_env
  ai_key_secrets     = var.ai_key_secrets
  enable_vertex_ai   = var.enable_vertex_ai

  enable_phone_dialin          = var.enable_phone_dialin
  phone_provider               = var.phone_provider
  phone_agent_image            = var.phone_agent_image
  phone_agent_zone             = var.phone_agent_zone
  transcription_retention_days = var.transcription_retention_days

  cloudsql_connection_name = var.cloudsql_connection_name
  cloudsql_project_id      = var.cloudsql_project_id
  cloudsql_instance_name   = var.cloudsql_instance_name
  create_database          = var.create_database
  database_name            = var.database_name

  public_base_url     = var.public_base_url
  min_instances       = var.min_instances
  max_instances       = var.max_instances
  scheduler_time_zone = var.scheduler_time_zone
  scheduler_paused    = var.scheduler_paused
  deletion_protection = true

  github_repository  = var.github_repository
  github_environment = "production"

  alerts_enabled        = var.alerts_enabled
  notification_channels = var.notification_channels
  enable_uptime_check   = var.enable_uptime_check
}
