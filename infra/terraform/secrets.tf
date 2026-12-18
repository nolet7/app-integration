resource "random_password" "api_key" {
  length  = 40
  special = false
}

resource "random_password" "crm_client_secret" {
  count   = local.use_clone ? 1 : 0
  length  = 40
  special = false
}

resource "random_password" "metrics_token" {
  length  = 40
  special = false
}

locals {
  generated_secrets = merge({
    "sync-api-key"      = random_password.api_key.result
    "metrics-token"     = random_password.metrics_token.result
    "sync-database-url" = "postgresql://${google_sql_user.app.name}:${random_password.db.result}@/${google_sql_database.app.name}?host=/cloudsql/${google_sql_database_instance.main.connection_name}"
    }, local.use_clone ? {
    "crm-client-secret" = random_password.crm_client_secret[0].result
  } : {})
}

resource "google_secret_manager_secret" "generated" {
  for_each  = local.generated_secrets
  secret_id = "${local.name}-${each.key}"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "generated" {
  for_each    = local.generated_secrets
  secret      = google_secret_manager_secret.generated[each.key].id
  secret_data = each.value
}

# With a real Salesforce org the connected-app secret is added by hand, never through Terraform:
#   printf '%s' "$SECRET" | gcloud secrets versions add crm-sync-prod-crm-client-secret --data-file=-
resource "google_secret_manager_secret" "crm_client_secret_external" {
  count     = local.use_clone ? 0 : 1
  secret_id = "${local.name}-crm-client-secret"
  replication {
    auto {}
  }
}

locals {
  crm_secret_id = try(google_secret_manager_secret.generated["crm-client-secret"].secret_id,
  one(google_secret_manager_secret.crm_client_secret_external[*].secret_id))
}

resource "google_secret_manager_secret_iam_member" "sync_access" {
  for_each  = toset(concat([for k, v in google_secret_manager_secret.generated : v.secret_id], [local.crm_secret_id]))
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.sync.email}"
}

resource "google_secret_manager_secret_iam_member" "crm_access" {
  count     = local.use_clone ? 1 : 0
  secret_id = local.crm_secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${one(google_service_account.crm[*].email)}"
}
