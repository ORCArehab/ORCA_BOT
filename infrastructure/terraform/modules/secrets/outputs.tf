output "secret_ids" {
  description = "Short name => secret_id (e.g. bot-oauth => orca-ai-stg-bot-oauth)."
  value       = { for k, s in google_secret_manager_secret.this : k => s.secret_id }
}

output "secret_names" {
  description = "Short name => full resource name projects/NUMBER/secrets/ID."
  value       = { for k, s in google_secret_manager_secret.this : k => s.name }
}
