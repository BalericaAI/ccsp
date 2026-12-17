# Monthly scan: Cloud Scheduler calls the Compute API directly to create a VM
# from the template. The fixed name doubles as a concurrency guard: if last
# month's VM somehow still exists, the create fails instead of stacking scans.
resource "google_cloud_scheduler_job" "scan" {
  name        = "${var.name_prefix}-monthly-scan"
  description = "Create an OpenVAS scan VM"
  region      = var.region
  schedule    = var.schedule_cron
  time_zone   = var.schedule_timezone
  paused      = !var.schedule_enabled

  attempt_deadline = "180s"
  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri = format(
      "https://compute.googleapis.com/compute/v1/projects/%s/zones/%s/instances?sourceInstanceTemplate=%s",
      var.project_id, var.zone, urlencode(google_compute_instance_template.scan.self_link)
    )
    headers = { "Content-Type" = "application/json" }
    body = base64encode(jsonencode({
      name   = "${local.instance_prefix}-scheduled"
      labels = { "openvas-scan" = "true", "requested-by" = "schedule" }
    }))

    oauth_token {
      service_account_email = google_service_account.scheduler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
}
