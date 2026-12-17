# State lives in the bucket created by bootstrap/. Bucket and region are
# supplied at init time:
#   terraform init -backend-config="bucket=<state_bucket>" -backend-config="region=<region>"
terraform {
  backend "s3" {
    key          = "openvas-ecs/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}
