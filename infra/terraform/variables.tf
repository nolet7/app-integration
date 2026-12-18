variable "project_id" {
  type = string
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "env" {
  description = "staging or prod"
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.env)
    error_message = "env must be staging or prod."
  }
}

variable "image" {
  description = "Full image reference, ideally by digest: REGION-docker.pkg.dev/PROJECT/REPO/app@sha256:..."
  type        = string
}

variable "domain" {
  description = "Hostname for the operator dashboard behind IAP, e.g. crm-sync.example.com"
  type        = string
}

variable "crm_base_url" {
  description = "Salesforce instance URL. Empty deploys the Forcefield clone (staging only)."
  type        = string
  default     = ""
}

variable "crm_client_id" {
  type    = string
  default = "crm-sync"
}

variable "operator_emails" {
  type = list(string)
}

variable "viewer_emails" {
  type    = list(string)
  default = []
}

variable "alert_email" {
  type = string
}

variable "sql_tier" {
  type    = string
  default = "db-custom-1-3840"
}

variable "sql_high_availability" {
  type    = bool
  default = false
}

variable "llm_provider" {
  type    = string
  default = "vertex"
}

variable "vertex_location" {
  type    = string
  default = "us-central1"
}

variable "vertex_model" {
  description = "Confirm availability in your project before applying."
  type        = string
  default     = "gemini-2.5-flash"
}

variable "embedding_model" {
  type    = string
  default = ""
}

variable "sync_schedule" {
  type    = string
  default = "*/15 * * * *"
}

variable "time_zone" {
  type    = string
  default = "America/New_York"
}

variable "require_marketing_consent" {
  type    = bool
  default = true
}
