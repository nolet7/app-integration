locals {
  name      = "crm-sync-${var.env}"
  use_clone = var.crm_base_url == ""
  apis = ["run.googleapis.com", "sqladmin.googleapis.com", "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com", "cloudscheduler.googleapis.com", "aiplatform.googleapis.com",
    "iap.googleapis.com", "compute.googleapis.com", "monitoring.googleapis.com", "logging.googleapis.com",
  "cloudtrace.googleapis.com", "storage.googleapis.com"]
}

data "google_project" "this" {}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}

# ------------------------------------------------------------ identities
resource "google_service_account" "sync" {
  account_id   = "${local.name}-svc"
  display_name = "CRM sync service and jobs (${var.env})"
}

resource "google_service_account" "crm" {
  count        = local.use_clone ? 1 : 0
  account_id   = "${local.name}-crm"
  display_name = "Forcefield CRM clone (${var.env})"
}

resource "google_service_account" "scheduler" {
  account_id   = "${local.name}-sched"
  display_name = "Scheduler: starts sync jobs (${var.env})"
}

resource "google_project_iam_member" "sync_roles" {
  for_each = toset(["roles/cloudsql.client", "roles/aiplatform.user", "roles/logging.logWriter",
  "roles/monitoring.metricWriter", "roles/cloudtrace.agent"])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.sync.email}"
}

# ------------------------------------------------------- landing zone
resource "google_storage_bucket" "landing" {
  name                        = "${var.project_id}-${local.name}-landing"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true
  }
  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "landing_reader" {
  bucket = google_storage_bucket.landing.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.sync.email}"
}
