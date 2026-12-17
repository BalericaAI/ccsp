############################
# Service accounts
############################

resource "google_service_account" "scan" {
  account_id   = "${var.name_prefix}-scan-vm"
  display_name = "OpenVAS scan VM"
}

resource "google_service_account" "mcp" {
  account_id   = "${var.name_prefix}-mcp"
  display_name = "OpenVAS MCP server"
}

resource "google_service_account" "scheduler" {
  account_id   = "${var.name_prefix}-scheduler"
  display_name = "OpenVAS monthly scan trigger"
}

############################
# Scan VM: write logs, read/write its bucket objects, pull runner image, delete itself
############################

resource "google_project_iam_member" "scan_logs" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = google_service_account.scan.member
}

resource "google_storage_bucket_iam_member" "scan_objects" {
  bucket = google_storage_bucket.scans.name
  role   = "roles/storage.objectUser"
  member = google_service_account.scan.member
}

resource "google_artifact_registry_repository_iam_member" "scan_pull" {
  location   = var.region
  repository = var.artifact_registry_repo
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.scan.member
}

resource "google_project_iam_custom_role" "scan_self_delete" {
  role_id     = replace("${var.name_prefix}_scan_self_delete", "-", "_")
  title       = "OpenVAS scan VM self-delete"
  permissions = ["compute.instances.delete", "compute.instances.get"]
}

# Only scan VMs (by name prefix) can be deleted by the scan VM identity.
resource "google_project_iam_member" "scan_self_delete" {
  project = var.project_id
  role    = google_project_iam_custom_role.scan_self_delete.id
  member  = google_service_account.scan.member
  condition {
    title      = "scan-vms-only"
    expression = "resource.name.startsWith(\"projects/${var.project_id}/zones/${var.zone}/instances/${local.instance_prefix}-\")"
  }
}

############################
# Launchers (MCP server and Cloud Scheduler): create/list/delete scan VMs
# roles/compute.instanceAdmin.v1 is project-wide; use a dedicated project.
############################

resource "google_project_iam_member" "launcher_compute" {
  for_each = {
    mcp       = google_service_account.mcp.member
    scheduler = google_service_account.scheduler.member
  }
  project = var.project_id
  role    = "roles/compute.instanceAdmin.v1"
  member  = each.value
}

resource "google_service_account_iam_member" "launcher_act_as_scan" {
  for_each = {
    mcp       = google_service_account.mcp.member
    scheduler = google_service_account.scheduler.member
  }
  service_account_id = google_service_account.scan.name
  role               = "roles/iam.serviceAccountUser"
  member             = each.value
}

############################
# MCP server: bucket objects, token hashes, sign URLs as itself, pull image
############################

resource "google_storage_bucket_iam_member" "mcp_objects" {
  bucket = google_storage_bucket.scans.name
  role   = "roles/storage.objectUser"
  member = google_service_account.mcp.member
}

resource "google_secret_manager_secret_iam_member" "mcp_tokens" {
  secret_id = google_secret_manager_secret.mcp_tokens.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.mcp.member
}

# V4 signed URLs from Cloud Run go through IAM signBlob on our own SA.
resource "google_service_account_iam_member" "mcp_sign_self" {
  service_account_id = google_service_account.mcp.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = google_service_account.mcp.member
}

resource "google_artifact_registry_repository_iam_member" "mcp_pull" {
  location   = var.region
  repository = var.artifact_registry_repo
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.mcp.member
}
