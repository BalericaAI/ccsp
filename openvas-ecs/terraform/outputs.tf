output "region" {
  value = local.region
}

output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "scan_launch_template_id" {
  description = "Scan VMs are launched from this template (by the scheduler and the MCP server)."
  value       = aws_launch_template.scan.id
}

output "scanner_role" {
  description = "Instance-profile role the scan VM runs as. Allow inbound from the scanner SG on your targets."
  value       = aws_iam_role.scan_vm.name
}

output "subnet_ids" {
  value = var.subnet_ids
}

output "scanner_security_group_id" {
  description = "Allow inbound from this SG (or the subnet CIDRs) on your targets."
  value       = aws_security_group.scanner.id
}

output "report_bucket" {
  value = aws_s3_bucket.reports.bucket
}

output "log_group" {
  value = aws_cloudwatch_log_group.scan.name
}

output "runner_repository_url" {
  value = data.aws_ecr_repository.runner.repository_url
}

output "schedule_name" {
  value = aws_scheduler_schedule.scan.name
}

output "mcp_url" {
  description = "Endpoint for Claude Code: claude mcp add --transport http openvas <this>/mcp ..."
  value       = local.mcp_url
}

output "mcp_alb_dns_name" {
  description = "Point mcp_domain_name here (CNAME/alias) if you didn't set route53_zone_id."
  value       = aws_lb.mcp.dns_name
}

output "mcp_token_secret_id" {
  value = aws_secretsmanager_secret.mcp_tokens.arn
}
