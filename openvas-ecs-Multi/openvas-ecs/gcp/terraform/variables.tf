############################
# Placement
############################

variable "project_id" {
  description = "GCP project. A dedicated project for the scanner is strongly recommended (keeps IAM blast radius small)."
  type        = string
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "zone" {
  description = "Zone the scan VM runs in (must be in region)."
  type        = string
  default     = "us-central1-a"
}

variable "name_prefix" {
  description = "Prefix for resource names. Must match gcp/bootstrap."
  type        = string
  default     = "openvas"
}

variable "network" {
  description = "VPC network name or self link the scanner attaches to. It must route to every target VPC (peering, NCC or VPN between VPCs)."
  type        = string
}

variable "subnetwork" {
  description = "Subnetwork self link for the scan VM (no external IP; needs Cloud NAT for image pulls)."
  type        = string
}

variable "create_nat" {
  description = "Create a Cloud Router + Cloud NAT for the scanner's region on `network`. Leave false if NAT already exists."
  type        = bool
  default     = false
}

variable "enable_iap_ssh" {
  description = "Allow SSH to scan VMs through IAP (for debugging: gcloud compute ssh --tunnel-through-iap)."
  type        = bool
  default     = false
}

variable "artifact_registry_repo" {
  description = "Artifact Registry Docker repo created by gcp/bootstrap."
  type        = string
  default     = "openvas"
}

############################
# Scan definition (same meaning as on AWS)
############################

variable "scan_targets" {
  type = list(string)
  validation {
    condition     = length(var.scan_targets) > 0
    error_message = "Provide at least one scan target."
  }
}

variable "scan_exclude_hosts" {
  type    = list(string)
  default = []
}

variable "alive_test" {
  type    = string
  default = "ICMP & TCP-ACK Service Ping"
}

variable "scan_config_id" {
  type    = string
  default = "daba56c8-73ec-11df-a475-002264764cea" # Full and fast
}

variable "port_list_id" {
  type    = string
  default = "33d0cd82-57c6-11e1-8ed1-406186ea4fc5" # All IANA assigned TCP
}

variable "max_hosts" {
  type    = number
  default = 20
}

variable "max_checks" {
  type    = number
  default = 4
}

variable "max_scan_hours" {
  type    = number
  default = 168
}

variable "feed_wait_hours" {
  type    = number
  default = 8
}

variable "min_qod" {
  type    = number
  default = 70
}

############################
# Scan VM
############################

variable "machine_type" {
  type    = string
  default = "e2-standard-4" # 4 vCPU / 16 GB
}

variable "disk_size_gb" {
  type    = number
  default = 100
}

variable "use_spot" {
  description = "Spot VMs cost ~60-90% less but can be preempted mid-scan (the partial work is lost)."
  type        = bool
  default     = false
}

variable "keep_vm_on_failure" {
  description = "Keep a VM whose runner failed (exit 1) for debugging. It is still deleted at max run duration."
  type        = bool
  default     = false
}

variable "greenbone_image_tag" {
  type    = string
  default = "stable"
}

variable "feed_release" {
  type    = string
  default = "24.10"
}

variable "runner_image_tag" {
  description = "Set by the pipeline (git SHA)."
  type        = string
}

variable "mcp_image_tag" {
  description = "Set by the pipeline (git SHA)."
  type        = string
}

############################
# Schedule
############################

variable "schedule_enabled" {
  type    = bool
  default = true
}

variable "schedule_cron" {
  description = "Cloud Scheduler cron (unix format). Default: 02:00 on the 1st of each month."
  type        = string
  default     = "0 2 1 * *"
}

variable "schedule_timezone" {
  type    = string
  default = "America/Chicago"
}

############################
# MCP server
############################

variable "mcp_domain_name" {
  description = "Optional. If set, the MCP server sits behind a global HTTPS load balancer with a Google-managed cert and a Cloud Armor IP allowlist. If empty, users connect straight to the Cloud Run URL (token auth only)."
  type        = string
  default     = ""
}

variable "mcp_allowed_cidrs" {
  description = "Source CIDRs allowed through Cloud Armor (required when mcp_domain_name is set)."
  type        = list(string)
  default     = []
}

variable "dns_managed_zone" {
  description = "Optional Cloud DNS managed zone name; if set, an A record for mcp_domain_name is created."
  type        = string
  default     = ""
}

variable "allowed_target_cidrs" {
  description = "Ranges MCP users may scan. Defaults to scan_targets."
  type        = list(string)
  default     = []
}

variable "max_target_addresses" {
  type    = number
  default = 262144
}

############################
# Retention
############################

variable "report_retention_days" {
  type    = number
  default = 400
}
