# Operators reach the dashboard through an HTTPS load balancer with Identity-Aware Proxy.
# IAP authenticates Google identities; the app verifies IAP's signed header and applies operator/viewer roles.

resource "google_compute_global_address" "sync" {
  name = "${local.name}-ip"
}

resource "google_compute_managed_ssl_certificate" "sync" {
  name = "${local.name}-cert"
  managed {
    domains = [var.domain]
  }
}

resource "google_compute_region_network_endpoint_group" "sync" {
  name                  = "${local.name}-neg"
  region                = var.region
  network_endpoint_type = "SERVERLESS"
  cloud_run {
    service = local.name # by name, not by reference: the service's IAP_AUDIENCE depends on this backend
  }
}

resource "google_compute_backend_service" "sync" {
  name                  = "${local.name}-backend"
  protocol              = "HTTPS"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  backend {
    group = google_compute_region_network_endpoint_group.sync.id
  }
  iap {
    enabled = true
  }
  log_config {
    enable = true
  }
}

resource "google_compute_url_map" "sync" {
  name            = "${local.name}-urlmap"
  default_service = google_compute_backend_service.sync.id
}

resource "google_compute_target_https_proxy" "sync" {
  name             = "${local.name}-https"
  url_map          = google_compute_url_map.sync.id
  ssl_certificates = [google_compute_managed_ssl_certificate.sync.id]
}

resource "google_compute_global_forwarding_rule" "sync" {
  name                  = "${local.name}-fr"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.sync.address
  port_range            = "443"
  target                = google_compute_target_https_proxy.sync.id
}

resource "google_iap_web_backend_service_iam_member" "users" {
  for_each            = toset(concat(var.operator_emails, var.viewer_emails))
  web_backend_service = google_compute_backend_service.sync.name
  role                = "roles/iap.httpsResourceAccessor"
  member              = "user:${each.value}"
}

# IAP's service agent must be allowed to invoke the Cloud Run service behind the load balancer.
resource "google_cloud_run_v2_service_iam_member" "iap_invokes_sync" {
  name     = google_cloud_run_v2_service.sync.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-iap.iam.gserviceaccount.com"
}
