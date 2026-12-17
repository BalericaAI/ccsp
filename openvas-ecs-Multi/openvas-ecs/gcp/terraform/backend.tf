# State lives in the bucket created by gcp/bootstrap. Supply it at init:
#   terraform init -backend-config="bucket=<GCP_TF_STATE_BUCKET>"
terraform {
  backend "gcs" {
    prefix = "openvas/gcp"
  }
}
