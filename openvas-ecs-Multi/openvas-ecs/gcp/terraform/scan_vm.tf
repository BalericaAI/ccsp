# Template for the short-lived scan VM. The MCP server and Cloud Scheduler
# create one VM per scan from it; the VM deletes itself when the runner exits.
resource "google_compute_instance_template" "scan" {
  name_prefix  = "${local.instance_prefix}-"
  description  = "OpenVAS scan host (one per scan, self-deleting)"
  machine_type = var.machine_type
  tags         = ["openvas-scanner"]
  labels = {
    openvas-scan = "true"
  }

  disk {
    source_image = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
    disk_size_gb = var.disk_size_gb
    disk_type    = "pd-balanced"
    boot         = true
    auto_delete  = true
  }

  network_interface {
    subnetwork = var.subnetwork
    # no access_config: internal IP only
  }

  service_account {
    email  = google_service_account.scan.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    startup-script          = file("${path.module}/files/startup.sh")
    openvas-bucket          = google_storage_bucket.scans.name
    openvas-registry        = local.registry
    openvas-keep-on-failure = tostring(var.keep_vm_on_failure)
    enable-oslogin          = "TRUE"
    block-project-ssh-keys  = "TRUE"
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  scheduling {
    provisioning_model          = var.use_spot ? "SPOT" : "STANDARD"
    preemptible                 = var.use_spot
    automatic_restart           = !var.use_spot
    on_host_maintenance         = var.use_spot ? "TERMINATE" : "MIGRATE"
    instance_termination_action = "DELETE"

    # Hard kill switch: the VM is deleted after this long no matter what.
    max_run_duration {
      seconds = (var.max_scan_hours + var.feed_wait_hours + 2) * 3600
    }
  }

  lifecycle {
    create_before_destroy = true
  }

  depends_on = [
    google_storage_bucket_object.compose,
    google_storage_bucket_object.defaults,
  ]
}
