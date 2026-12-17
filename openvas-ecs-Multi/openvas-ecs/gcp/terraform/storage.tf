# One bucket, four prefixes:
#   config/    compose.yaml + defaults.env (Terraform)
#   requests/  per-scan overrides and stop flags (MCP server / scanctl)
#   status/    runner heartbeat + final log tail (scan VM)
#   reports/   results (scan VM), the system of record
resource "google_storage_bucket" "scans" {
  name                        = "${var.project_id}-${var.name_prefix}-scans"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age            = var.report_retention_days
      matches_prefix = ["reports/"]
    }
    action {
      type = "Delete"
    }
  }

  lifecycle_rule {
    condition {
      age            = 30
      matches_prefix = ["status/", "requests/"]
    }
    action {
      type = "Delete"
    }
  }

  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_object" "compose" {
  bucket       = google_storage_bucket.scans.name
  name         = "config/compose.yaml"
  content_type = "application/yaml"
  content = templatefile("${path.module}/files/compose.yaml.tftpl", {
    feed_release = var.feed_release
    gb_tag       = var.greenbone_image_tag
    runner_image = "${local.image_base}/runner:${var.runner_image_tag}"
  })
}

resource "google_storage_bucket_object" "defaults" {
  bucket       = google_storage_bucket.scans.name
  name         = "config/defaults.env"
  content_type = "text/plain"
  content = templatefile("${path.module}/files/defaults.env.tftpl", {
    targets         = join(",", var.scan_targets)
    exclude         = join(",", var.scan_exclude_hosts)
    alive_test      = var.alive_test
    scan_config_id  = var.scan_config_id
    port_list_id    = var.port_list_id
    max_hosts       = var.max_hosts
    max_checks      = var.max_checks
    max_scan_hours  = var.max_scan_hours
    feed_wait_hours = var.feed_wait_hours
    min_qod         = var.min_qod
    name_prefix     = var.name_prefix
  })
}

# Token hashes; versions are added by `gcp/scanctl mcp-user`, never by Terraform.
resource "google_secret_manager_secret" "mcp_tokens" {
  secret_id = "${var.name_prefix}-mcp-tokens"
  replication {
    auto {}
  }
}
