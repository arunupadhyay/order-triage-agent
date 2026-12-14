variable "aws_region" {
  type        = string
  description = "AWS region for dev resources"
  default     = "us-east-1"
}

variable "project_name" {
  type        = string
  description = "Project prefix for AWS resources"
  default     = "order-triage-agent"
}

variable "image_tag" {
  type        = string
  description = "Container image tag in ECR"
  default     = "v2"
}

variable "bedrock_model_id" {
  type        = string
  description = "Bedrock foundation model or cross-region inference profile ID"
  default     = "arn:aws:bedrock:us-east-1:113732353370:inference-profile/us.amazon.nova-lite-v1:0"
}