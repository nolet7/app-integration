locals {
  sql_conn   = google_sql_database_instance.main.connection_name
  crm_url    = local.use_clone ? one(google_cloud_run_v2_service.crm[*].uri) : var.crm_base_url
  secret_env = {
    CRM_CLIENT_SECRET = local.crm_secret_id
    SYNC_API_KEY      = google_secret_manager_secret.generated["sync-api-key"].secret_id
    SYNC_DATABASE_URL = google_secret_manager_secret.generated["sync-database-url"].secret_id
    METRICS_TOKEN     = google_secret_manager_secret.generated["metrics-token"].secret_id
  }
  plain_env = merge({
    APP_ENV                   = var.env
    CRM_BASE_URL              = local.crm_url
    CRM_CLIENT_ID             = var.crm_client_id
    LLM_PROVIDER              = var.llm_provider
    GOOGLE_CLOUD_PROJECT      = var.project_id
    VERTEX_LOCATION           = var.vertex_location
    VERTEX_MODEL              = var.vertex_model
    EMBEDDING_MODEL           = var.embedding_model
    MARKETING_SOURCE          = "gs://${google_storage_bucket.landing.name}/exports/"
    REQUIRE_MARKETING_CONSENT = tostring(var.require_marketing_consent)
    OPERATOR_AUTH             = "iap"
    IAP_AUDIENCE              = "/projects/${data.google_project.this.number}/global/backendServices/${google_compute_backend_service.sync.generated_id}"
    OPERATOR_EMAILS           = join(",", var.operator_emails)
    VIEWER_EMAILS             = join(",", var.viewer_emails)
    }, local.use_clone ? {
    CRM_ID_TOKEN_AUDIENCE = local.crm_url
  } : {})
}

# ------------------------------------------------- Forcefield clone (staging)
resource "google_cloud_run_v2_service" "crm" {
  count    = local.use_clone ? 1 : 0
  name     = "${local.name}-forcefield"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = one(google_service_account.crm[*].email)
    scaling {
      min_instance_count = 1
      max_instance_count = 1 # the clone keeps its data in the container
    }
    containers {
      image   = var.image
      command = ["sh", "-c", "exec uvicorn salesforce_clone.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'"]
      env {
        name  = "FORCEFIELD_DB_PATH"
        value = "/tmp/forcefield.db"
      }
      env {
        name  = "FORCEFIELD_CLIENT_ID"
        value = var.crm_client_id
      }
      env {
        name = "FORCEFIELD_CLIENT_SECRET"
        value_source {
          secret_key_ref {
            secret  = local.crm_secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "FORCEFIELD_ADMIN_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.generated["sync-api-key"].secret_id
            version = "latest"
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.crm_access]
}

resource "google_cloud_run_v2_service_iam_member" "sync_invokes_crm" {
  count    = local.use_clone ? 1 : 0
  name     = google_cloud_run_v2_service.crm[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.sync.email}"
}

# ----------------------------------------------------------- sync service
resource "google_cloud_run_v2_service" "sync" {
  name     = local.name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" # only reachable through the IAP load balancer

  template {
    service_account = google_service_account.sync.email
    timeout         = "300s"
    scaling {
      min_instance_count = var.env == "prod" ? 1 : 0
      max_instance_count = 4
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [local.sql_conn]
      }
    }
    containers {
      image = var.image
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle = false # background runs started from the dashboard keep CPU
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      dynamic "env" {
        for_each = local.plain_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
      startup_probe {
        http_get {
          path = "/health"
        }
      }
      liveness_probe {
        http_get {
          path = "/health"
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.sync_access, google_project_iam_member.sync_roles]
}

# ------------------------------------------------------------------ jobs
locals {
  jobs = {
    run       = { args = ["-m", "app.cli", "sync", "--direction", "both"], timeout = "3600s" }
    migrate   = { args = ["-m", "app.cli", "migrate"], timeout = "600s" }
    retention = { args = ["-m", "app.cli", "retention"], timeout = "600s" }
    reconcile = { args = ["-m", "app.cli", "reconcile"], timeout = "1800s" }
  }
}

resource "google_cloud_run_v2_job" "jobs" {
  for_each = local.jobs
  name     = "${local.name}-${each.key}"
  location = var.region

  template {
    task_count = 1
    template {
      service_account = google_service_account.sync.email
      timeout         = each.value.timeout
      max_retries     = 1
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [local.sql_conn]
        }
      }
      containers {
        image   = var.image
        command = ["python"]
        args    = each.value.args
        resources {
          limits = {
            cpu    = "1"
            memory = "1Gi"
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
        dynamic "env" {
          for_each = local.plain_env
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = local.secret_env
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.sync_access]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs_jobs" {
  for_each = google_cloud_run_v2_job.jobs
  name     = each.value.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

# Scheduled runs start Cloud Run Jobs through the Run Admin API with the scheduler's own identity:
# no shared API key stored in the scheduler.
resource "google_cloud_scheduler_job" "jobs" {
  for_each = {
    run       = var.sync_schedule
    reconcile = "15 2 * * *"
    retention = "45 3 * * *"
  }
  name      = "${local.name}-${each.key}"
  region    = var.region
  schedule  = each.value
  time_zone = var.time_zone
  retry_config {
    retry_count = 1
  }
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.jobs[each.key].name}:run"
    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }
}
