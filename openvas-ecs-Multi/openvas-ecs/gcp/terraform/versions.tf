terraform {
  required_version = ">= 1.10"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.20, < 8.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region

  default_labels = {
    project    = "openvas"
    managed-by = "terraform"
  }
}

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  registry        = "${var.region}-docker.pkg.dev"
  image_base      = "${local.registry}/${var.project_id}/${var.artifact_registry_repo}"
  instance_prefix = "${var.name_prefix}-scan"
}
