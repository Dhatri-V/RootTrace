# ---------- Load balancer: /api/* and health/docs go to the API, everything else to the dashboard ----------

resource "aws_lb" "main" {
  name               = "${local.name}-alb"
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id
}

resource "aws_lb_target_group" "api" {
  name        = "${local.name}-api"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check {
    path    = "/healthz"
    matcher = "200"
  }
  deregistration_delay = 15
}

resource "aws_lb_target_group" "dashboard" {
  name        = "${local.name}-dashboard"
  port        = 8501
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id
  health_check {
    path    = "/_stcore/health"
    matcher = "200"
  }
  stickiness {
    type    = "lb_cookie"
    enabled = true # Streamlit keeps a websocket session per browser
  }
  deregistration_delay = 15
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.dashboard.arn
  }
}

resource "aws_lb_listener_rule" "api" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern {
      values = ["/api/*", "/healthz", "/readyz", "/docs", "/openapi.json"]
    }
  }
}

# ---------- IAM: one execution role, one least-privilege role per service ----------

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-task-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "read-cloudrca-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.database_url.arn, aws_secretsmanager_secret.llm_api_key.arn]
    }]
  })
}

resource "aws_iam_role" "api" {
  name               = "${local.name}-api"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "api" {
  name = "enqueue-jobs"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
      Resource = aws_sqs_queue.jobs.arn
    }]
  })
}

resource "aws_iam_role" "worker" {
  name               = "${local.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "worker" {
  name = "consume-jobs"
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
      Resource = aws_sqs_queue.jobs.arn
    }]
  })
}

resource "aws_iam_role" "dashboard" {
  name               = "${local.name}-dashboard"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json # no AWS permissions: it only calls the API
}

# ---------- ECS: cluster, logs, three services ----------

resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "disabled" # extra cost; CloudWatch logs and service metrics are enough for the demo
  }
}

resource "aws_ecs_cluster_capacity_providers" "main" {
  cluster_name       = aws_ecs_cluster.main.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]
}

# Private DNS so the dashboard reaches the API inside the VPC: api.cloudrca.local
resource "aws_service_discovery_private_dns_namespace" "main" {
  name = "${local.name}.local"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "api" {
  name = "api"
  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.main.id
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
  health_check_custom_config {
    failure_threshold = 1
  }
}

resource "aws_cloudwatch_log_group" "service" {
  for_each          = toset(["api", "worker", "dashboard"])
  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = 7
}

locals {
  queue_env = [
    { name = "CLOUDRCA_JOB_QUEUE_URL", value = aws_sqs_queue.jobs.url },
    { name = "AWS_REGION", value = var.region },
    { name = "CLOUDRCA_BLOB_BUCKET", value = aws_s3_bucket.data.bucket },
  ]
  database_secret = [{ name = "CLOUDRCA_DATABASE_URL", valueFrom = aws_secretsmanager_secret.database_url.arn }]
  # Specialists and the main RCA agent both call OpenRouter on AWS (the laptop's Ollama is not reachable).
  llm_env = [
    { name = "CLOUDRCA_QWEN_PROVIDER_PROFILE", value = "cloudrca-qwen" },
    { name = "CLOUDRCA_QWEN_BASE_URL", value = "https://openrouter.ai/api/v1" },
    { name = "CLOUDRCA_QWEN_MODEL", value = var.specialist_model },
    { name = "CLOUDRCA_QWEN_API_KEY_ENV", value = "OPENROUTER_API_KEY" },
    { name = "CLOUDRCA_SPECIALIST_TIMEOUT_SECONDS", value = "120" },
    { name = "CLOUDRCA_SPECIALIST_MAX_EVENTS", value = "100" },
    { name = "CLOUDRCA_SPECIALIST_MAX_PROMPT_CHARACTERS", value = "50000" },
    { name = "CLOUDRCA_SPECIALIST_MAX_REPAIR_ATTEMPTS", value = "2" },
    { name = "CLOUDRCA_SPECIALIST_PROMPT_VERSION", value = "specialist-v1" },
    { name = "CLOUDRCA_GLM_PROVIDER_PROFILE", value = "cloudrca-openrouter" },
    { name = "CLOUDRCA_GLM_BASE_URL", value = "https://openrouter.ai/api/v1" },
    { name = "CLOUDRCA_GLM_MODEL", value = var.main_rca_model },
    { name = "CLOUDRCA_GLM_API_KEY_ENV", value = "OPENROUTER_API_KEY" },
    { name = "CLOUDRCA_MAIN_RCA_TIMEOUT_SECONDS", value = "300" },
    { name = "CLOUDRCA_MAIN_RCA_MAX_EVENTS", value = "100" },
    { name = "CLOUDRCA_MAIN_RCA_MAX_PROMPT_CHARACTERS", value = "50000" },
    { name = "CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS", value = "2" },
    { name = "CLOUDRCA_MAIN_RCA_PROMPT_VERSION", value = "main-rca-v2" },
    { name = "CLOUDRCA_PIPELINE_MAX_INCIDENTS", value = "10" },
  ]
  services = {
    api = {
      cpu         = 256, memory = 512, port = 8000, role = aws_iam_role.api.arn, spot = false
      environment = local.queue_env
      secrets     = local.database_secret
    }
    dashboard = {
      cpu         = 256, memory = 1024, port = 8501, role = aws_iam_role.dashboard.arn, spot = false
      environment = [{ name = "CLOUDRCA_BACKEND_URL", value = "http://api.${aws_service_discovery_private_dns_namespace.main.name}:8000" }]
      secrets     = []
    }
    worker = {
      cpu         = 512, memory = 1024, port = null, role = aws_iam_role.worker.arn, spot = true
      environment = concat(local.queue_env, local.llm_env)
      secrets = concat(local.database_secret, [
        { name = "OPENROUTER_API_KEY", valueFrom = aws_secretsmanager_secret.llm_api_key.arn },
      ])
    }
  }
}

resource "aws_ecs_task_definition" "service" {
  for_each                 = local.services
  family                   = "${local.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = each.value.role
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name         = each.key
    image        = "${aws_ecr_repository.service[each.key].repository_url}:${var.image_tag}"
    essential    = true
    environment  = each.value.environment
    secrets      = each.value.secrets
    portMappings = each.value.port == null ? [] : [{ containerPort = each.value.port, protocol = "tcp" }]
    stopTimeout  = 120 # a worker finishes its current job after SIGTERM when it can
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.service[each.key].name
        awslogs-region        = var.region
        awslogs-stream-prefix = each.key
      }
    }
  }])
}

resource "aws_ecs_service" "service" {
  for_each               = local.services
  name                   = each.key
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.service[each.key].arn
  desired_count          = 1
  enable_execute_command = false
  capacity_provider_strategy {
    capacity_provider = each.value.spot ? "FARGATE_SPOT" : "FARGATE"
    weight            = 1
  }
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.services.id]
    assign_public_ip = true # no NAT gateway in the trimmed design
  }
  dynamic "service_registries" {
    for_each = each.key == "api" ? [1] : []
    content {
      registry_arn = aws_service_discovery_service.api.arn
    }
  }
  dynamic "load_balancer" {
    for_each = each.value.port == null ? [] : [each.value.port]
    content {
      target_group_arn = each.key == "api" ? aws_lb_target_group.api.arn : aws_lb_target_group.dashboard.arn
      container_name   = each.key
      container_port   = load_balancer.value
    }
  }
  depends_on = [aws_lb_listener.http, aws_ecs_cluster_capacity_providers.main, aws_secretsmanager_secret_version.database_url]
  lifecycle {
    ignore_changes = [desired_count] # the worker's desired count belongs to auto scaling
  }
}

# A rule holds at most five paths, so the console has its own.
resource "aws_lb_listener_rule" "console" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 20
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
  condition {
    path_pattern {
      values = ["/ui", "/ui/*"]
    }
  }
}

# ---------- Worker auto scaling on queue depth (1 to var.worker_max_tasks) ----------

resource "aws_appautoscaling_target" "worker" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.service["worker"].name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = 1
  max_capacity       = var.worker_max_tasks
}

resource "aws_appautoscaling_policy" "worker_queue_depth" {
  name               = "${local.name}-worker-queue-depth"
  service_namespace  = aws_appautoscaling_target.worker.service_namespace
  resource_id        = aws_appautoscaling_target.worker.resource_id
  scalable_dimension = aws_appautoscaling_target.worker.scalable_dimension
  policy_type        = "TargetTrackingScaling"
  target_tracking_scaling_policy_configuration {
    target_value       = 2 # about two waiting jobs per worker
    scale_in_cooldown  = 300
    scale_out_cooldown = 60
    customized_metric_specification {
      metric_name = "ApproximateNumberOfMessagesVisible"
      namespace   = "AWS/SQS"
      statistic   = "Average"
      dimensions {
        name  = "QueueName"
        value = aws_sqs_queue.jobs.name
      }
    }
  }
}

# ---------- Alarms: failed jobs piling up in the dead-letter queue ----------

resource "aws_cloudwatch_metric_alarm" "dead_letters" {
  alarm_name          = "${local.name}-failed-jobs"
  alarm_description   = "Analysis jobs failed three times and were moved to the dead-letter queue"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dead_letter.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
