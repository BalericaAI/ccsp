output "mcp_url" {
  description = "Claude Code endpoint is <this>/mcp"
  value       = local.mcp_url
}

output "mcp_lb_ip" {
  description = "Point mcp_domain_name's A record here (if you didn't set dns_managed_zone). The managed cert goes ACTIVE once DNS resolves."
  value       = local.use_lb ? google_compute_global_address.mcp[0].address : null
}

output "bucket" {
  value = google_storage_bucket.scans.name
}

output "token_secret" {
  value = google_secret_manager_secret.mcp_tokens.id
}

output "project_id" {
  value = var.project_id
}

output "zone" {
  value = var.zone
}

output "instance_template" {
  value = google_compute_instance_template.scan.self_link
}

output "instance_prefix" {
  value = local.instance_prefix
}

output "scanner_service_account" {
  description = "Allow inbound from this SA on target firewall rules (same VPC)."
  value       = google_service_account.scan.email
}

output "scanner_subnet_cidr" {
  description = "Allow inbound from this range on targets in peered VPCs."
  value       = data.google_compute_subnetwork.scan.ip_cidr_range
}

output "scheduler_job" {
  value = google_cloud_scheduler_job.scan.name
}
