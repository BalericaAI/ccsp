############################
# Placement
############################

variable "aws_region" {
  description = "Region to deploy the scanner into."
  type        = string
}

variable "name_prefix" {
  description = "Prefix for all resource names."
  type        = string
  default     = "openvas"
}

variable "vpc_id" {
  description = "VPC the scanner runs in. It must be able to route to every target VPC (peering or Transit Gateway)."
  type        = string
}

variable "subnet_ids" {
  description = "Private subnets for the scanner host and task ENI. Need outbound internet via NAT (Greenbone registry, ECR, S3, CloudWatch, SSM)."
  type        = list(string)
}

variable "tags" {
  description = "Extra tags applied to every resource."
  type        = map(string)
  default     = {}
}

############################
# Scan definition
############################

variable "scan_targets" {
  description = "Hosts/CIDRs/ranges to scan, e.g. [\"10.10.0.0/16\", \"10.20.4.0/24\"]."
  type        = list(string)

  validation {
    condition     = length(var.scan_targets) > 0
    error_message = "Provide at least one scan target."
  }
}

variable "scan_exclude_hosts" {
  description = "Hosts/CIDRs to exclude from the scan."
  type        = list(string)
  default     = []
}

variable "alive_test" {
  description = <<-EOT
    GMP alive test. ICMP is often blocked by security groups in AWS, so the default adds TCP-ACK.
    Options: "Scan Config Default", "ICMP Ping", "TCP-ACK Service Ping", "TCP-SYN Service Ping",
    "ICMP & TCP-ACK Service Ping", "Consider Alive" (thorough but slow on sparse CIDRs).
  EOT
  type        = string
  default     = "ICMP & TCP-ACK Service Ping"
}

variable "scan_config_id" {
  description = "Scan config UUID. Default = \"Full and fast\"."
  type        = string
  default     = "daba56c8-73ec-11df-a475-002264764cea"
}

variable "port_list_id" {
  description = "Port list UUID. Default = \"All IANA assigned TCP\". Use 730ef368-57e2-11e1-a90f-406186ea4fc5 for \"All TCP and Nmap top 100 UDP\"."
  type        = string
  default     = "33d0cd82-57c6-11e1-8ed1-406186ea4fc5"
}

variable "max_hosts" {
  description = "Hosts scanned in parallel."
  type        = number
  default     = 20
}

variable "max_checks" {
  description = "NVTs run in parallel per host."
  type        = number
  default     = 4
}

variable "max_scan_hours" {
  description = "Safety cap. The scan is stopped (partial report still exported) after this many hours."
  type        = number
  default     = 168
}

variable "min_qod" {
  description = "Minimum Quality of Detection (%) for results included in exported reports."
  type        = number
  default     = 70
}

############################
# Schedule
############################

variable "schedule_enabled" {
  description = "Enable the recurring scan schedule."
  type        = bool
  default     = true
}

variable "schedule_expression" {
  description = "EventBridge Scheduler expression. Default: 02:00 on the 1st of every month."
  type        = string
  default     = "cron(0 2 1 * ? *)"
}

variable "schedule_timezone" {
  description = "IANA time zone for the schedule."
  type        = string
  default     = "America/Chicago"
}

############################
# Compute / images
############################

variable "instance_type" {
  description = "Deprecated (ECS host). Kept for compatibility; scan VM uses scan_instance_type."
  type        = string
  default     = "m6i.xlarge"
}

variable "scan_instance_type" {
  description = "EC2 instance type for the per-scan Docker host. 4 vCPU / 16 GiB is a comfortable floor."
  type        = string
  default     = "m6i.xlarge"
}

variable "keep_vm_on_failure" {
  description = "Keep a scan VM whose runner failed (exit 1) for debugging instead of self-terminating."
  type        = bool
  default     = false
}

variable "task_memory_mib" {
  description = "Task memory reservation. Must fit within the instance's registered memory (~15 GiB usable on m6i.xlarge)."
  type        = number
  default     = 14336
}

variable "root_volume_size_gb" {
  description = "Root EBS size. Holds images, feeds, Postgres and Redis for the run."
  type        = number
  default     = 100
}

variable "greenbone_image_tag" {
  description = "Tag for gvmd, pg-gvm, ospd-openvas and openvas-scanner images. Pin a version for reproducibility."
  type        = string
  default     = "stable"
}

variable "feed_release" {
  description = "FEED_RELEASE used by the vulnerability-tests, data-objects and report-formats containers."
  type        = string
  default     = "24.10"
}

variable "runner_image_tag" {
  description = "Runner image tag in ECR. The deploy pipeline sets this to the git commit SHA."
  type        = string
}

variable "mcp_image_tag" {
  description = "MCP server image tag in ECR. The deploy pipeline sets this to the git commit SHA."
  type        = string
}

############################
# Retention
############################

variable "report_retention_days" {
  description = "Days to keep reports in S3 (current and noncurrent versions)."
  type        = number
  default     = 400
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 30
}

############################
# MCP server
############################

variable "public_subnet_ids" {
  description = "Subnets for the MCP load balancer. Public subnets for an internet-facing ALB, private ones if mcp_internal = true."
  type        = list(string)
}

variable "mcp_internal" {
  description = "Make the MCP load balancer internal (users must reach the VPC over corporate network/VPN)."
  type        = bool
  default     = false
}

variable "mcp_domain_name" {
  description = "Hostname users connect to, e.g. openvas-mcp.example.com. Must match mcp_certificate_arn."
  type        = string
}

variable "mcp_certificate_arn" {
  description = "ACM certificate ARN (same region) covering mcp_domain_name."
  type        = string
}

variable "route53_zone_id" {
  description = "Optional Route 53 hosted zone ID. If set, an alias record for mcp_domain_name is created."
  type        = string
  default     = ""
}

variable "mcp_allowed_cidrs" {
  description = "Source CIDRs allowed to reach the MCP endpoint on 443 (office egress IPs, home IPs, etc.)."
  type        = list(string)

  validation {
    condition     = length(var.mcp_allowed_cidrs) > 0
    error_message = "List at least one CIDR allowed to reach the MCP endpoint."
  }
}

variable "allowed_target_cidrs" {
  description = "Ranges MCP users may scan. Defaults to scan_targets. Requests outside these are refused by the server."
  type        = list(string)
  default     = []
}

variable "max_target_addresses" {
  description = "Upper bound on addresses in a single MCP-initiated scan."
  type        = number
  default     = 262144
}

############################
# Networking mode (set true when running in public subnets without NAT)
############################

variable "mcp_assign_public_ip" {
  description = "Assign a public IP to the MCP Fargate task. Required when it runs in public subnets with no NAT gateway (e.g. the default VPC), so it can reach ECR/AWS APIs over the internet gateway."
  type        = bool
  default     = false
}

variable "create_s3_gateway_endpoint" {
  description = "Create an S3 gateway VPC endpoint so the scan task ENI can upload reports to S3 without a NAT gateway. Useful when running in public subnets without NAT."
  type        = bool
  default     = false
}
