resource "google_monitoring_notification_channel" "email" {
  display_name = "CRM sync ${var.env} on-call"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
}

resource "google_logging_metric" "run_finished" {
  name   = "${local.name}-run-finished"
  filter = "jsonPayload.logger=\"crmsync.engine\" AND jsonPayload.msg=\"sync run finished\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key        = "status"
      value_type = "STRING"
    }
  }
  label_extractors = {
    status = "EXTRACT(jsonPayload.status)"
  }
}

resource "google_monitoring_alert_policy" "run_failed" {
  display_name = "CRM sync ${var.env}: a sync run failed"
  combiner     = "OR"
  conditions {
    display_name = "failed runs > 0"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.run_finished.name}\" AND metric.label.status=\"failed\" AND resource.type=\"cloud_run_job\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  documentation {
    content   = "See docs/runbooks/sync-run-failed.md"
    mime_type = "text/markdown"
  }
  notification_channels = [google_monitoring_notification_channel.email.id]
}

resource "google_monitoring_alert_policy" "no_successful_run" {
  display_name = "CRM sync ${var.env}: no successful run in 1 hour"
  combiner     = "OR"
  conditions {
    display_name = "successful runs absent"
    condition_absent {
      filter   = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.run_finished.name}\" AND metric.label.status=\"success\" AND resource.type=\"cloud_run_job\""
      duration = "3600s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  documentation {
    content   = "See docs/runbooks/sync-run-failed.md"
    mime_type = "text/markdown"
  }
  notification_channels = [google_monitoring_notification_channel.email.id]
}

resource "google_monitoring_alert_policy" "service_errors" {
  display_name = "CRM sync ${var.env}: 5xx responses"
  combiner     = "OR"
  conditions {
    display_name = "5xx rate"
    condition_threshold {
      filter          = "metric.type=\"run.googleapis.com/request_count\" AND resource.type=\"cloud_run_revision\" AND resource.label.service_name=\"${google_cloud_run_v2_service.sync.name}\" AND metric.label.response_code_class=\"5xx\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "300s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  documentation {
    content   = "See docs/runbooks/service-errors.md"
    mime_type = "text/markdown"
  }
  notification_channels = [google_monitoring_notification_channel.email.id]
}
