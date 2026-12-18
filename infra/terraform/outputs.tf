output "dashboard_url" {
  value = "https://${var.domain}"
}

output "load_balancer_ip" {
  description = "Point the dashboard DNS A record here; the managed certificate activates once DNS resolves."
  value       = google_compute_global_address.sync.address
}

output "landing_bucket" {
  value = "gs://${google_storage_bucket.landing.name}/exports/"
}

output "crm_url" {
  value = local.crm_url
}

output "sql_connection_name" {
  value = google_sql_database_instance.main.connection_name
}

output "jobs" {
  value = { for k, j in google_cloud_run_v2_job.jobs : k => j.name }
}
