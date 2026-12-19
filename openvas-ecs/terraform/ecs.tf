# ECS cluster for the always-on MCP server (Fargate). The scan host is no longer
# an ECS task on an EC2 ASG — it's a self-deleting EC2 instance running docker
# compose (see scan_vm.tf), which sidesteps the 10-container-per-task ECS limit.

resource "aws_ecs_cluster" "this" {
  name = var.name_prefix

  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE"]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
    base              = 1
  }
}
