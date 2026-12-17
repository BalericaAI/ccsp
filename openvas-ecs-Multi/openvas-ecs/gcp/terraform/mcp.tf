# MCP server on Cloud Run (scales to zero; it is stateless).
#
# Auth is the app's own per-user bearer tokens, so Cloud Run's IAM invoker
# check is disabled. Optionally put it behind a global HTTPS load balancer
# with a Cloud Armor IP allowlist (set mcp_domain_name + mcp_allowed_cidrs);
# then Cloud Run only accepts traffic from the load balancer.

locals {
  use_lb               = var.mcp_domain_name != ""
  run_url              = "https://${var.name_prefix}-mcp-${data.google_project.this.number}.${var.region}.run.app"
  mcp_url              = local.use_lb ? "https://${var.mcp_domain_name}" : local.run_url
  allowed_target_cidrs = length(var.allowed_target_cidrs) > 0 ? var.allowed_target_cidrs : var.scan_targets

  mcp_env = {
    CLOUD                  = "gcp"
    MCP_PUBLIC_URL         = local.mcp_url
    GCP_PROJECT            = var.project_id
    GCP_ZONE               = var.zone
    SCAN_INSTANCE_TEMPLATE = google_compute_instance_template.scan.self_link
    SCAN_INSTANCE_PREFIX   = local.instance_prefix
    SIGNER_SERVICE_ACCOUNT = google_service_account.mcp.email
    REPORT_BUCKET          = google_storage_bucket.scans.name
    TOKEN_SECRET_ID        = google_secret_manager_secret.mcp_tokens.id
    ALLOWED_TARGET_CIDRS   = join(",", local.allowed_target_cidrs)
    DEFAULT_TARGETS        = join(",", var.scan_targets)
    MAX_TARGET_ADDRESSES   = tostring(var.max_target_addresses)
  }
}

check "lb_needs_allowlist" {
  assert {
    condition     = !local.use_lb || length(var.mcp_allowed_cidrs) > 0
    error_message = "mcp_domain_name is set but mcp_allowed_cidrs is empty: Cloud Armor would block everyone."
  }
}

resource "google_cloud_run_v2_service" "mcp" {
  name                 = "${var.name_prefix}-mcp"
  location             = var.region
  ingress              = local.use_lb ? "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" : "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  template {
    service_account                  = google_service_account.mcp.email
    max_instance_request_concurrency = 40
    timeout                          = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = "${local.image_base}/mcp:${var.mcp_image_tag}"

      ports {
        container_port = 8000
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle = true
      }

      dynamic "env" {
        for_each = local.mcp_env
        content {
          name  = env.key
          value = env.value
        }
      }

      startup_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 3
        failure_threshold = 10
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.mcp_tokens,
    google_artifact_registry_repository_iam_member.mcp_pull,
  ]
}

############################
# Optional: HTTPS load balancer + Cloud Armor allowlist
############################

resource "google_compute_region_network_endpoint_group" "mcp" {
  count                 = local.use_lb ? 1 : 0
  name                  = "${var.name_prefix}-mcp-neg"
  region                = var.region
  network_endpoint_type = "SERVERLESS"
  cloud_run {
    service = google_cloud_run_v2_service.mcp.name
  }
}

resource "google_compute_security_policy" "mcp" {
  count = local.use_lb ? 1 : 0
  name  = "${var.name_prefix}-mcp-allowlist"

  # Cloud Armor allows at most 10 ranges per rule.
  dynamic "rule" {
    for_each = chunklist(var.mcp_allowed_cidrs, 10)
    content {
      action   = "allow"
      priority = 1000 + rule.key
      match {
        versioned_expr = "SRC_IPS_V1"
        config {
          src_ip_ranges = rule.value
        }
      }
      description = "MCP clients"
    }
  }

  rule {
    action   = "deny(403)"
    priority = 2147483647
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    description = "Default deny"
  }
}

resource "google_compute_backend_service" "mcp" {
  count                 = local.use_lb ? 1 : 0
  name                  = "${var.name_prefix}-mcp"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTPS"
  security_policy       = google_compute_security_policy.mcp[0].id

  backend {
    group = google_compute_region_network_endpoint_group.mcp[0].id
  }
}

resource "google_compute_url_map" "mcp" {
  count           = local.use_lb ? 1 : 0
  name            = "${var.name_prefix}-mcp"
  default_service = google_compute_backend_service.mcp[0].id
}

resource "google_compute_managed_ssl_certificate" "mcp" {
  count = local.use_lb ? 1 : 0
  name  = "${var.name_prefix}-mcp-cert"
  managed {
    domains = [var.mcp_domain_name]
  }
}

resource "google_compute_ssl_policy" "mcp" {
  count           = local.use_lb ? 1 : 0
  name            = "${var.name_prefix}-mcp-tls"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
}

resource "google_compute_target_https_proxy" "mcp" {
  count            = local.use_lb ? 1 : 0
  name             = "${var.name_prefix}-mcp"
  url_map          = google_compute_url_map.mcp[0].id
  ssl_certificates = [google_compute_managed_ssl_certificate.mcp[0].id]
  ssl_policy       = google_compute_ssl_policy.mcp[0].id
}

resource "google_compute_global_address" "mcp" {
  count = local.use_lb ? 1 : 0
  name  = "${var.name_prefix}-mcp-ip"
}

resource "google_compute_global_forwarding_rule" "mcp" {
  count                 = local.use_lb ? 1 : 0
  name                  = "${var.name_prefix}-mcp-https"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.mcp[0].address
  port_range            = "443"
  target                = google_compute_target_https_proxy.mcp[0].id
}

resource "google_dns_record_set" "mcp" {
  count        = local.use_lb && var.dns_managed_zone != "" ? 1 : 0
  managed_zone = var.dns_managed_zone
  name         = "${var.mcp_domain_name}."
  type         = "A"
  ttl          = 300
  rrdatas      = [google_compute_global_address.mcp[0].address]
}
