# Recurring scan: EventBridge Scheduler launches a fresh scan VM from the launch
# template (universal AWS-SDK target -> ec2:RunInstances). The VM runs the scan
# and deletes itself; the scheduled run uses the default targets in defaults.env.

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${var.name_prefix}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "RunScanInstance"
    actions   = ["ec2:RunInstances"]
    resources = ["*"]
  }
  statement {
    sid       = "TagOnRun"
    actions   = ["ec2:CreateTags"]
    resources = ["arn:${local.partition}:ec2:${local.region}:${local.account_id}:*/*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:CreateAction"
      values   = ["RunInstances"]
    }
  }
  statement {
    sid       = "PassScanRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.scan_vm.arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "run-scan-vm"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

resource "aws_scheduler_schedule" "scan" {
  name        = "${var.name_prefix}-scan"
  description = "Launch an OpenVAS scan VM"
  state       = var.schedule_enabled ? "ENABLED" : "DISABLED"

  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = var.schedule_timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:${local.partition}:scheduler:::aws-sdk:ec2:runInstances"
    role_arn = aws_iam_role.scheduler.arn

    input = jsonencode({
      LaunchTemplate = {
        LaunchTemplateId = aws_launch_template.scan.id
        Version          = "$Latest"
      }
      MinCount = 1
      MaxCount = 1
      SubnetId = var.subnet_ids[0]
    })

    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 2
    }
  }
}
