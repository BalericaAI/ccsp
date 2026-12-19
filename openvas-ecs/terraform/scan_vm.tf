# Scan host: a fresh EC2 instance per scan that runs the full Greenbone stack
# via docker compose and deletes itself when the runner exits. This replaces the
# ECS scan task (ECS caps a task at 10 containers; Greenbone's compose has 15).
# The MCP server and Cloud Scheduler launch instances from this launch template.

data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

locals {
  scan_registry = local.greenbone_registry
  runner_image  = "${data.aws_ecr_repository.runner.repository_url}:${var.runner_image_tag}"
}

############################
# Config objects the VM fetches at boot (compose + runner env defaults)
############################

resource "aws_s3_object" "compose" {
  bucket = aws_s3_bucket.reports.id
  key    = "config/compose.yaml"
  content = templatefile("${path.module}/files/compose.yaml.tftpl", {
    reg          = local.scan_registry
    feed_release = var.feed_release
    gb_tag       = var.greenbone_image_tag
    runner_image = local.runner_image
  })
  content_type = "text/yaml"
}

resource "aws_s3_object" "defaults" {
  bucket       = aws_s3_bucket.reports.id
  key          = "config/defaults.env"
  content      = <<-ENV
    GVMD_SOCKET=/run/gvmd/gvmd.sock
    GVM_USERNAME=admin
    GVM_PASSWORD=admin
    TARGETS=${join(",", var.scan_targets)}
    EXCLUDE_HOSTS=${join(",", var.scan_exclude_hosts)}
    ALIVE_TEST=${var.alive_test}
    SCAN_CONFIG_ID=${var.scan_config_id}
    PORT_LIST_ID=${var.port_list_id}
    MAX_HOSTS=${var.max_hosts}
    MAX_CHECKS=${var.max_checks}
    MAX_SCAN_HOURS=${var.max_scan_hours}
    MIN_QOD=${var.min_qod}
    S3_BUCKET=${aws_s3_bucket.reports.bucket}
    S3_PREFIX=reports
    SCAN_NAME=${var.name_prefix}-scheduled
    REQUESTED_BY=schedule
  ENV
  content_type = "text/plain"
}

############################
# IAM: what the scan VM may do
############################

resource "aws_iam_role" "scan_vm" {
  name               = "${var.name_prefix}-scan-vm"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

data "aws_iam_policy_document" "scan_vm" {
  statement {
    sid       = "WriteReportsAndStatus"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.reports.arn}/reports/*", "${aws_s3_bucket.reports.arn}/status/*"]
  }
  statement {
    sid       = "ReadConfig"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.reports.arn}/config/*"]
  }
  statement {
    sid       = "ReportsKms"
    actions   = ["kms:GenerateDataKey", "kms:Encrypt", "kms:Decrypt"]
    resources = [aws_kms_key.reports.arn]
  }
  statement {
    sid       = "EcrAuth"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrPullRunner"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
    resources = [data.aws_ecr_repository.runner.arn]
  }
  # Delete itself when the scan finishes. Scoped to scanner-tagged instances.
  statement {
    sid       = "SelfTerminate"
    actions   = ["ec2:TerminateInstances"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/OpenvasScanner"
      values   = ["true"]
    }
  }
}

resource "aws_iam_role_policy" "scan_vm" {
  name   = "scan-vm"
  role   = aws_iam_role.scan_vm.id
  policy = data.aws_iam_policy_document.scan_vm.json
}

resource "aws_iam_instance_profile" "scan_vm" {
  name = "${var.name_prefix}-scan-vm"
  role = aws_iam_role.scan_vm.name
}

############################
# Launch template
############################

resource "aws_launch_template" "scan" {
  name_prefix   = "${var.name_prefix}-scan-"
  image_id      = data.aws_ssm_parameter.ubuntu.value
  instance_type = var.scan_instance_type

  iam_instance_profile {
    arn = aws_iam_instance_profile.scan_vm.arn
  }

  vpc_security_group_ids = [aws_security_group.scanner.id]

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2 # the runner container reaches IMDS through the docker bridge
    http_endpoint               = "enabled"
    instance_metadata_tags      = "enabled" # per-scan overrides are read from instance tags
  }

  block_device_mappings {
    device_name = "/dev/sda1" # Ubuntu root
    ebs {
      volume_size           = var.root_volume_size_gb
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(templatefile("${path.module}/files/scan-userdata.sh.tftpl", {
    region          = local.region
    bucket          = aws_s3_bucket.reports.bucket
    ecr_registry    = "${local.account_id}.dkr.ecr.${local.region}.amazonaws.com"
    report_prefix   = "reports"
    keep_on_failure = tostring(var.keep_vm_on_failure)
  }))

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name           = "${var.name_prefix}-scan"
      OpenvasScanner = "true"
    }
  }

  # Config objects must exist before an instance boots and fetches them.
  depends_on = [aws_s3_object.compose, aws_s3_object.defaults]
}
