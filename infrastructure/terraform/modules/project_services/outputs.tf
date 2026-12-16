output "enabled_services" {
  description = "Set of enabled service names."
  value       = sort([for s in google_project_service.this : s.service])
}
