# Two security groups, no ingress on either.
#
# - host:    the EC2 container instance (image pulls, ECS agent, SSM).
# - scanner: the task ENI (awsvpc). This is the source address of every probe,
#            so target security groups/NACLs must allow inbound from it.
#            In the same VPC or across peering (same region) you can reference
#            this SG ID; across a Transit Gateway, allow the subnet CIDRs instead.

resource "aws_security_group" "host" {
  name        = "${var.name_prefix}-host"
  description = "OpenVAS ECS container instance"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_egress_rule" "host_all" {
  security_group_id = aws_security_group.host.id
  description       = "Image pulls (Greenbone registry, ECR), ECS/SSM endpoints"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_security_group" "scanner" {
  name        = "${var.name_prefix}-scanner"
  description = "OpenVAS scan task ENI - source of all scan traffic"
  vpc_id      = var.vpc_id
}

# A vulnerability scanner needs every port/protocol toward its targets, plus
# HTTPS to S3 for report upload. Tighten to target CIDRs + S3 prefix list if
# your policy requires it.
resource "aws_vpc_security_group_egress_rule" "scanner_all" {
  security_group_id = aws_security_group.scanner.id
  description       = "Scan traffic to targets and report upload to S3"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# Optional S3 gateway endpoint. With the scan task in a public subnet but no
# NAT gateway, the task ENI has no route to the internet, so the runner's
# report upload would fail. A (free) S3 gateway endpoint gives it a private
# route to S3. Only created when create_s3_gateway_endpoint = true.
data "aws_route_tables" "vpc" {
  count  = var.create_s3_gateway_endpoint ? 1 : 0
  vpc_id = var.vpc_id
}

resource "aws_vpc_endpoint" "s3" {
  count             = var.create_s3_gateway_endpoint ? 1 : 0
  vpc_id            = var.vpc_id
  service_name      = "com.amazonaws.${local.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = data.aws_route_tables.vpc[0].ids

  tags = { Name = "${var.name_prefix}-s3" }
}
