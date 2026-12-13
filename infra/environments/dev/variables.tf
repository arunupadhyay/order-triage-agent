variable "aws_region" {
  type        = string
  description = "AWS region for dev resources"
  default     = "ap-south-1"
}

variable "project_name" {
  type        = string
  description = "Project prefix for AWS resources"
  default     = "order-triage-agent"
}

variable "image_tag" {
  type        = string
  description = "Container image tag in ECR"
  default     = "v1"
}