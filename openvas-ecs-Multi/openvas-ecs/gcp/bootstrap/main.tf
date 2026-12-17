# One-time GCP bootstrap, applied locally by a project owner:
#   - enables the APIs the stack needs
#   - GCS bucket for Terraform state
#   - Artifact Registry repo the pipeline pushes images to
#   - Workload Identity Federation for GitHub Actions + plan/deploy service accounts
#
#   cd gcp/bootstrap && terraform init && terraform apply -var project_id=... -var github_repo=OWNER/REPO

terraform {
  required_version = ">= 1.10"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.20, < 8.0"
    }
  }
}

variable "project_id" {
  description = "Dedicated project for the scanner (recommended)."
  type        = string
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "name_prefix" {
  description = "Must match name_prefix in gcp/terraform."
  type        = string
  default     = "openvas"
}

variable "github_repo" {
  description = "OWNER/REPO allowed to authenticate."
  type        = string
}

variable "deploy_environment" {
  description = "GitHub environment whose jobs may impersonate the deploy SA (put required reviewers on it)."
  type        = string
  default     = "production-gcp"
}

provider "google" {
  project = var.project_id
  region  = var.region
}


############################
# APIs
############################

resource "google_project_service" "apis" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "serviceusage.googleapis.com",
    "storage.googleapis.com",
    "sts.googleapis.com",
    "dns.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

############################
# State bucket + image repo
############################

resource "google_storage_bucket" "state" {
  name                        = "${var.project_id}-${var.name_prefix}-tfstate"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true
  }
  depends_on = [google_project_service.apis]
}

resource "google_artifact_registry_repository" "images" {
  repository_id = var.name_prefix
  location      = var.region
  format        = "DOCKER"
  description   = "OpenVAS runner + MCP server images"

  docker_config {
    immutable_tags = true
  }

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }
  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition {
      older_than = "7776000s" # 90 days
    }
  }

  depends_on = [google_project_service.apis]
}

############################
# Workload Identity Federation for GitHub Actions
############################

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "${var.name_prefix}-github"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.apis]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub OIDC"

  attribute_mapping = {
    "google.subject"        = "assertion.sub"
    "attribute.repository"  = "assertion.repository"
    "attribute.environment" = "assertion.environment"
    "attribute.ref"         = "assertion.ref"
  }
  # Only tokens from this repository are accepted at all.
  attribute_condition = "assertion.repository == '${var.github_repo}'"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

locals {
  pool = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}"
}

############################
# Plan SA: read-only, plus state lock
############################

resource "google_service_account" "plan" {
  account_id   = "${var.name_prefix}-gha-plan"
  display_name = "GitHub Actions: terraform plan"
}

resource "google_project_iam_member" "plan" {
  for_each = toset(["roles/viewer", "roles/iam.securityReviewer"])
  project  = var.project_id
  role     = each.value
  member   = google_service_account.plan.member
}

resource "google_storage_bucket_iam_member" "plan_state" {
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = google_service_account.plan.member
}

# Any workflow run in the repo (PRs included) may plan.
resource "google_service_account_iam_member" "plan_wif" {
  service_account_id = google_service_account.plan.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "${local.pool}/attribute.repository/${var.github_repo}"
}

############################
# Deploy SA: only from the protected GitHub environment
############################

resource "google_service_account" "deploy" {
  account_id   = "${var.name_prefix}-gha-deploy"
  display_name = "GitHub Actions: deploy"
}

resource "google_project_iam_member" "deploy" {
  for_each = toset([
    "roles/editor",
    "roles/resourcemanager.projectIamAdmin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.roleAdmin",
    "roles/run.admin",
    "roles/secretmanager.admin",
    "roles/storage.admin",
    "roles/artifactregistry.admin",
    "roles/compute.securityAdmin",
    "roles/iam.serviceAccountUser",
  ])
  project = var.project_id
  role    = each.value
  member  = google_service_account.deploy.member
}

resource "google_service_account_iam_member" "deploy_wif" {
  service_account_id = google_service_account.deploy.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "${local.pool}/attribute.environment/${var.deploy_environment}"
}

############################
# Outputs: paste into GitHub repository variables
############################

output "github_variables" {
  value = {
    GCP_PROJECT_ID      = var.project_id
    GCP_REGION          = var.region
    GCP_WIF_PROVIDER    = google_iam_workload_identity_pool_provider.github.name
    GCP_PLAN_SA         = google_service_account.plan.email
    GCP_DEPLOY_SA       = google_service_account.deploy.email
    GCP_TF_STATE_BUCKET = google_storage_bucket.state.name
  }
}

output "image_base" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}
