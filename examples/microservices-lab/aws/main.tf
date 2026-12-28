# The shop on AWS: one small server, its logs in CloudWatch, and one alarm for failing orders.
# Start, use and delete it with ./shop.sh

terraform {
  required_version = ">= 1.7"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.90" }
  }
}

variable "region" {
  type    = string
  default = "ap-southeast-2"
}

variable "allowed_cidr" {
  description = "Who may open the shop, for example your own address as x.x.x.x/32"
  type        = string
  validation {
    condition     = can(cidrhost(var.allowed_cidr, 0)) && var.allowed_cidr != "0.0.0.0/0"
    error_message = "Give an address range such as 203.0.113.7/32. The shop has no login, so it must not be open to everyone."
  }
}

variable "repository" {
  description = "Public GitHub repository that may deploy, as owner/name"
  type        = string
  default     = "Dhatri-V/RootTrace"
}

variable "github_subject" {
  description = "The repository's identity in GitHub sign-ins: sub_claim_prefix from `gh api repos/OWNER/NAME/actions/oidc/customization/sub`"
  type        = string
  default     = "repo:Dhatri-V@241341103/RootTrace@1494008118"
}

variable "create_github_provider" {
  description = "An AWS account holds one GitHub identity provider. Set to false when it already has one."
  type        = bool
  default     = true
}

locals {
  name       = "roottrace-shop"
  github_url = "token.actions.githubusercontent.com"
  provider   = var.create_github_provider ? aws_iam_openid_connect_provider.github[0].arn : data.aws_iam_openid_connect_provider.github[0].arn
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "roottrace-shop", ManagedBy = "terraform" }
  }
}

# ---------- Network: a small one of its own, so nothing else in the account is touched ----------

resource "aws_vpc" "shop" {
  cidr_block = "10.30.0.0/24"
  tags       = { Name = local.name }
}

resource "aws_subnet" "shop" {
  vpc_id     = aws_vpc.shop.id
  cidr_block = "10.30.0.0/25"
  tags       = { Name = local.name }
}

resource "aws_internet_gateway" "shop" {
  vpc_id = aws_vpc.shop.id
}

resource "aws_route_table" "shop" {
  vpc_id = aws_vpc.shop.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.shop.id
  }
}

resource "aws_route_table_association" "shop" {
  subnet_id      = aws_subnet.shop.id
  route_table_id = aws_route_table.shop.id
}

resource "aws_security_group" "shop" {
  name        = local.name
  description = "Only the shop gateway, only from the allowed address. No SSH."
  vpc_id      = aws_vpc.shop.id
  ingress {
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    cidr_blocks = [var.allowed_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ---------- Server ----------

data "aws_ssm_parameter" "linux" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_iam_role" "server" {
  name = "${local.name}-server"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ec2.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy_attachment" "server" {
  for_each   = toset(["AmazonSSMManagedInstanceCore", "CloudWatchAgentServerPolicy"])
  role       = aws_iam_role.server.name
  policy_arn = "arn:aws:iam::aws:policy/${each.key}"
}

resource "aws_iam_instance_profile" "server" {
  name = "${local.name}-server"
  role = aws_iam_role.server.name
}

resource "aws_instance" "shop" {
  ami                         = data.aws_ssm_parameter.linux.value
  instance_type               = "t4g.micro"
  subnet_id                   = aws_subnet.shop.id
  vpc_security_group_ids      = [aws_security_group.shop.id]
  associate_public_ip_address = true
  iam_instance_profile        = aws_iam_instance_profile.server.name
  user_data = templatefile("${path.module}/first_boot.sh", {
    repository = var.repository
    server     = base64encode(file("${path.module}/server.sh"))
    agent = base64encode(jsonencode({
      logs = { logs_collected = { files = { collect_list = [
        for service in ["gateway", "orders", "inventory"] : {
          file_path       = "/opt/roottrace/examples/microservices-lab/.deploy/app/logs/${service}.jsonl"
          log_group_name  = aws_cloudwatch_log_group.shop.name
          log_stream_name = service
        }
      ] } } }
      metrics = {
        namespace         = "RootTraceShop"
        append_dimensions = { InstanceId = "$${aws:InstanceId}" }
        metrics_collected = { mem = { measurement = ["mem_used_percent"] } }
      }
    }))
  })
  metadata_options {
    http_tokens = "required"
  }
  root_block_device {
    volume_type = "gp3"
    encrypted   = true
  }
  tags = { Name = local.name }
  lifecycle {
    ignore_changes = [ami, user_data] # replacing the server would delete the saved orders
  }
  depends_on = [aws_route_table_association.shop, aws_iam_role_policy_attachment.server]
}

# ---------- Logs and the alarm ----------

resource "aws_cloudwatch_log_group" "shop" {
  name              = "/${local.name}"
  retention_in_days = 7
}

resource "aws_cloudwatch_log_metric_filter" "failed_orders" {
  name           = "${local.name}-failed-orders"
  log_group_name = aws_cloudwatch_log_group.shop.name
  pattern        = "{ $.service = \"gateway\" && $.path = \"/orders\" && $.status_code >= 500 }"
  metric_transformation {
    namespace = "RootTraceShop"
    name      = "FailedOrders"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "failed_orders" {
  alarm_name          = "${local.name}-orders-failing"
  alarm_description   = "Three or more orders failed within one minute"
  namespace           = "RootTraceShop"
  metric_name         = "FailedOrders"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

# ---------- Deploy from GitHub without stored keys. The role can run this one command, nothing else. ----------

resource "aws_ssm_document" "shop" {
  name            = local.name
  document_type   = "Command"
  document_format = "JSON"
  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Deploy, roll back or list versions of the shop"
    parameters = {
      Action = { type = "String", allowedValues = ["deploy", "rollback", "history"] }
      Commit = { type = "String", default = "main", allowedPattern = "^(main|[0-9a-f]{40})$" }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "shop"
      inputs = { timeoutSeconds = "600", runCommand = ["/usr/local/bin/shop {{ Action }} {{ Commit }}"] }
    }]
  })
}

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_github_provider ? 1 : 0
  url            = "https://${local.github_url}"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_openid_connect_provider" "github" {
  count = var.create_github_provider ? 0 : 1
  url   = "https://${local.github_url}"
}

resource "aws_iam_role" "deploy" {
  name = "${local.name}-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = local.provider }
      Condition = { StringEquals = {
        "${local.github_url}:aud" = "sts.amazonaws.com"
        "${local.github_url}:sub" = "${var.github_subject}:ref:refs/heads/main"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "deploy" {
  name = "run-the-shop-command"
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ssm:SendCommand", Resource = [aws_ssm_document.shop.arn, aws_instance.shop.arn] },
      { Effect = "Allow", Action = "ssm:GetCommandInvocation", Resource = "*" }, # AWS offers no narrower scope
    ]
  })
}

# ---------- Read-only access for RootTrace: this alarm, these logs, and metric values. It can change nothing. ----------

data "aws_caller_identity" "current" {}

resource "aws_iam_role" "read" {
  name = "${local.name}-read"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" } }]
  })
}

resource "aws_iam_role_policy" "read" {
  name = "read-the-shop-evidence"
  role = aws_iam_role.read.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = "${aws_cloudwatch_log_group.shop.arn}:*" },
      { Effect = "Allow", Action = "cloudwatch:DescribeAlarms", Resource = aws_cloudwatch_metric_alarm.failed_orders.arn },
      { Effect = "Allow", Action = "cloudwatch:GetMetricData", Resource = "*" }, # AWS offers no narrower scope
    ]
  })
}

output "url" {
  value = "http://${aws_instance.shop.public_ip}:8080"
}

output "instance_id" {
  value = aws_instance.shop.id
}

output "region" {
  value = var.region
}

output "deploy_role" {
  value = aws_iam_role.deploy.arn
}

output "read_role" {
  value = aws_iam_role.read.arn
}

output "log_group" {
  value = aws_cloudwatch_log_group.shop.name
}
