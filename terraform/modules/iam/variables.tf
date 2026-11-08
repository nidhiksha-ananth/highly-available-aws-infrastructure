variable "project_name" {
  description = "Name of the project."
  type        = string
}

variable "environment" {
  description = "Deployment environment."
  type        = string
}

variable "enable_db_access" {
  type    = bool
  default = false
}

variable "db_secret_arn" {
  type    = string
  default = ""
}