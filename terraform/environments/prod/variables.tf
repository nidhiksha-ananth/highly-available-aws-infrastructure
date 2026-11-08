variable "aws_region" {
  description = "AWS region where resources will be deployed"
  type        = string
  default     = "ap-south-1"
}

variable "project_name" {
  description = "Name of the project."
  type        = string
  default     = "highly-available-aws-infrastructure"
}

variable "environment" {
  description = "The environment for the deployment prod."
  type        = string
  default     = "prod"
}