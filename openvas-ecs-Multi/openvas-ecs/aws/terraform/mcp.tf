# Always-on MCP server: small Fargate service behind an HTTPS ALB.
#
# It doesn't run OpenVAS. It starts/monitors/stops the scan task through the
# ECS API and serves reports from S3, so it stays up while the scan host is
# scaled to zero. Users authenticate with per-user bearer tokens whose
# SHA-256 hashes live in the Secrets Manager secret below.

locals {
  mcp_url              = "https://${var.mcp_domain_name}"
  allowed_target_cidrs = length(var.allowed_target_cidrs) > 0 ? var.allowed_target_cidrs : var.scan_targets
}

############################
# Token store (values managed by `scanctl mcp-user`, never by Terraform)
############################

resource "aws_secretsmanager_secret" "mcp_tokens" {
  name                    = "${var.name_prefix}/mcp-tokens"
  description             = "OpenVAS MCP user token hashes. Manage with: scanctl mcp-user add|remove|list"
  recovery_window_in_days = 7
}

############################
# Security groups
############################

resource "aws_security_group" "mcp_alb" {
  name        = "${var.name_prefix}-mcp-alb"
  description = "OpenVAS MCP load balancer"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "mcp_alb_https" {
  for_each          = toset(var.mcp_allowed_cidrs)
  security_group_id = aws_security_group.mcp_alb.id
  description       = "MCP clients"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = each.value
}

resource "aws_vpc_security_group_egress_rule" "mcp_alb_to_task" {
  security_group_id            = aws_security_group.mcp_alb.id
  description                  = "To MCP tasks"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.mcp.id
}

resource "aws_security_group" "mcp" {
  name        = "${var.name_prefix}-mcp"
  description = "OpenVAS MCP server task"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "mcp_from_alb" {
  security_group_id            = aws_security_group.mcp.id
  description                  = "From ALB"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000
  referenced_security_group_id = aws_security_group.mcp_alb.id
}

resource "aws_vpc_security_group_egress_rule" "mcp_https" {
  security_group_id = aws_security_group.mcp.id
  description       = "AWS APIs (ECS, S3, Logs, Secrets Manager) and image pulls"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

############################
# Load balancer
############################

resource "aws_lb" "mcp" {
  name                       = "${var.name_prefix}-mcp"
  load_balancer_type         = "application"
  internal                   = var.mcp_internal
  subnets                    = var.public_subnet_ids
  security_groups            = [aws_security_group.mcp_alb.id]
  drop_invalid_header_fields = true
  idle_timeout               = 300
}

resource "aws_lb_target_group" "mcp" {
  name        = "${var.name_prefix}-mcp"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = var.vpc_id

  deregistration_delay = 30

  health_check {
    path                = "/healthz"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "mcp_https" {
  load_balancer_arn = aws_lb.mcp.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.mcp_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.mcp.arn
  }
}

resource "aws_route53_record" "mcp" {
  count   = var.route53_zone_id == "" ? 0 : 1
  zone_id = var.route53_zone_id
  name    = var.mcp_domain_name
  type    = "A"

  alias {
    name                   = aws_lb.mcp.dns_name
    zone_id                = aws_lb.mcp.zone_id
    evaluate_target_health = true
  }
}

############################
# IAM: what the MCP server may do
############################

resource "aws_iam_role" "mcp" {
  name               = "${var.name_prefix}-mcp"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "mcp" {
  statement {
    sid       = "StartScans"
    actions   = ["ecs:RunTask"]
    resources = ["arn:${local.partition}:ecs:${local.region}:${local.account_id}:task-definition/${aws_ecs_task_definition.scan.family}:*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.this.arn]
    }
  }

  statement {
    sid       = "TagScanTasks"
    actions   = ["ecs:TagResource"]
    resources = ["arn:${local.partition}:ecs:${local.region}:${local.account_id}:task/${aws_ecs_cluster.this.name}/*"]
    condition {
      test     = "StringEquals"
      variable = "ecs:CreateAction"
      values   = ["RunTask"]
    }
  }

  statement {
    sid       = "WatchAndStopScans"
    actions   = ["ecs:DescribeTasks", "ecs:StopTask"]
    resources = ["arn:${local.partition}:ecs:${local.region}:${local.account_id}:task/${aws_ecs_cluster.this.name}/*"]
  }

  statement {
    sid       = "ListScans"
    actions   = ["ecs:ListTasks"]
    resources = ["*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.this.arn]
    }
  }

  statement {
    sid       = "PassScanRoles"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.execution.arn, aws_iam_role.task.arn]
    condition {
      test     = "StringLike"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }

  statement {
    sid       = "ReadRunnerLogs"
    actions   = ["logs:GetLogEvents"]
    resources = ["${aws_cloudwatch_log_group.scan.arn}:log-stream:runner/*"]
  }

  statement {
    sid       = "ListReports"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.reports.arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["reports/*"]
    }
  }

  statement {
    sid       = "ReadReports"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.reports.arn}/reports/*"]
  }

  statement {
    sid       = "DecryptReports"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.reports.arn]
  }

  statement {
    sid       = "ReadTokenHashes"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.mcp_tokens.arn]
  }
}

resource "aws_iam_role_policy" "mcp" {
  name   = "mcp-server"
  role   = aws_iam_role.mcp.id
  policy = data.aws_iam_policy_document.mcp.json
}

############################
# Task definition + service
############################

resource "aws_ecs_task_definition" "mcp" {
  family                   = "${var.name_prefix}-mcp"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.mcp.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([{
    name                   = "mcp"
    image                  = "${data.aws_ecr_repository.mcp.repository_url}:${var.mcp_image_tag}"
    essential              = true
    readonlyRootFilesystem = true
    portMappings           = [{ containerPort = 8000, protocol = "tcp" }]
    environment = [
      { name = "CLOUD", value = "aws" },
      { name = "AWS_REGION", value = local.region },
      { name = "MCP_PUBLIC_URL", value = local.mcp_url },
      { name = "ECS_CLUSTER", value = aws_ecs_cluster.this.name },
      { name = "SCAN_TASK_FAMILY", value = aws_ecs_task_definition.scan.family },
      { name = "SCAN_CAPACITY_PROVIDER", value = aws_ecs_capacity_provider.this.name },
      { name = "SCAN_SUBNETS", value = join(",", var.subnet_ids) },
      { name = "SCAN_SECURITY_GROUP", value = aws_security_group.scanner.id },
      { name = "SCAN_LOG_GROUP", value = aws_cloudwatch_log_group.scan.name },
      { name = "REPORT_BUCKET", value = aws_s3_bucket.reports.bucket },
      { name = "TOKEN_SECRET_ID", value = aws_secretsmanager_secret.mcp_tokens.arn },
      { name = "ALLOWED_TARGET_CIDRS", value = join(",", local.allowed_target_cidrs) },
      { name = "DEFAULT_TARGETS", value = join(",", var.scan_targets) },
      { name = "MAX_TARGET_ADDRESSES", value = tostring(var.max_target_addresses) },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.scan.name
        "awslogs-region"        = local.region
        "awslogs-stream-prefix" = "mcp"
      }
    }
  }])
}

resource "aws_ecs_service" "mcp" {
  name            = "${var.name_prefix}-mcp"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.mcp.arn
  desired_count   = 1

  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [aws_security_group.mcp.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.mcp.arn
    container_name   = "mcp"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  health_check_grace_period_seconds = 30

  depends_on = [aws_lb_listener.mcp_https, aws_ecs_cluster_capacity_providers.this]
}
