output "app_url" {
  description = "Dashboard (and /docs for the API) through the load balancer"
  value       = "http://${aws_lb.main.dns_name}"
}

output "ecr_repositories" {
  value = { for name, repo in aws_ecr_repository.service : name => repo.repository_url }
}

output "job_queue_url" {
  value = aws_sqs_queue.jobs.url
}

output "llm_secret_name" {
  description = "Put the OpenRouter key here before the worker can run jobs"
  value       = aws_secretsmanager_secret.llm_api_key.name
}
