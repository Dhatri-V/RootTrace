variable "region" {
  description = "AWS region for the whole stack"
  type        = string
  default     = "ap-south-1"
}

variable "aws_profile" {
  description = "AWS CLI profile with permission to create the stack (not the read-only collector profile)"
  type        = string
  default     = "cloudrca-deploy"
}

variable "allowed_cidr" {
  description = "Who may open the load balancer. Use your own IP as x.x.x.x/32 for the demo."
  type        = string
}

variable "image_tag" {
  description = "Container image tag pushed by deploy.sh"
  type        = string
  default     = "latest"
}

variable "specialist_model" {
  description = "OpenRouter model for the three specialist agents"
  type        = string
  default     = "nvidia/nemotron-3-ultra-550b-a55b:free"
}

variable "main_rca_model" {
  description = "OpenRouter model for the main RCA agent"
  type        = string
  default     = "nvidia/nemotron-3-ultra-550b-a55b:free"
}

variable "worker_max_tasks" {
  description = "Upper bound for worker auto scaling"
  type        = number
  default     = 3
}

variable "alert_email" {
  description = "Email address for CloudWatch alarm notifications (empty: no email subscription)"
  type        = string
  default     = ""
}
