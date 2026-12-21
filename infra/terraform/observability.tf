# Run metrics and alerts, built from the structured logs the functions already write.
#
# Every export run ends by logging one JSON `run_finished` event
# (whoop_exporter/observability.py): outcome, duration, record counts and the age
# of the newest record. Cloud Logging stores it as jsonPayload, and the log-based
# metrics below turn it into time series, so nothing extra runs inside the function.
# The event and field names are a contract between the two: tests/test_terraform.py
# fails if either side renames one.
#
# Alerts:
#   * failed runs: at least var.failed_runs_alert_threshold failures within an hour
#     (the Scheduler job retries, so a single failure that its retry fixes is not a page);
#   * stale data: the newest record a run fetched is older than var.max_data_age_hours.
#
# Known gap: a log-based metric cannot see a run that never starts (Scheduler paused,
# function deleted), because that writes no log line. Cloud Scheduler's own job
# status is the signal for that; see the README.

locals {
  export_events   = "jsonPayload.event=\"run_finished\" AND jsonPayload.job=\"whoop_export\""
  pipeline_events = "jsonPayload.event=\"run_finished\" AND jsonPayload.job=\"health_pipeline\" AND jsonPayload.outcome=\"success\""

  user_metric = "logging.googleapis.com/user"

  # Hours, roughly doubling, then days: one bucket per question an operator asks.
  age_buckets = [1, 6, 12, 24, 36, 48, 72, 96, 168, 336]
}

resource "google_logging_metric" "run_failures" {
  project     = var.project_id
  name        = "${var.name}-run-failures"
  description = "Export runs that ended in failure (run_finished, outcome=failure)."
  filter      = "${local.export_events} AND jsonPayload.outcome=\"failure\""

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }

  depends_on = [google_project_service.enabled]
}

resource "google_logging_metric" "data_age_hours" {
  project         = var.project_id
  name            = "${var.name}-data-age-hours"
  description     = "Age of the newest WHOOP record at the end of each successful run."
  filter          = "${local.export_events} AND jsonPayload.outcome=\"success\" AND jsonPayload.data_age_hours:*"
  value_extractor = "EXTRACT(jsonPayload.data_age_hours)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "h"
  }

  bucket_options {
    explicit_buckets {
      bounds = local.age_buckets
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_logging_metric" "records" {
  project         = var.project_id
  name            = "${var.name}-records"
  description     = "Records fetched per successful run (cycles, recovery, sleep and workouts)."
  filter          = "${local.export_events} AND jsonPayload.outcome=\"success\" AND jsonPayload.records_total:*"
  value_extractor = "EXTRACT(jsonPayload.records_total)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "1"
  }

  bucket_options {
    explicit_buckets {
      bounds = [1, 10, 50, 100, 250, 500, 1000, 2500]
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_logging_metric" "run_duration" {
  project         = var.project_id
  name            = "${var.name}-run-duration"
  description     = "Wall-clock duration of each run, successful or not."
  filter          = "${local.export_events} AND jsonPayload.duration_seconds:*"
  value_extractor = "EXTRACT(jsonPayload.duration_seconds)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "s"
  }

  bucket_options {
    explicit_buckets {
      bounds = [1, 5, 15, 30, 60, 120, 240]
    }
  }

  depends_on = [google_project_service.enabled]
}

# --- python -m health_pipeline.run, when it logs to this project -------------------------

resource "google_logging_metric" "pipeline_quality_errors" {
  count = var.pipeline_job_logs ? 1 : 0

  project         = var.project_id
  name            = "${var.name}-pipeline-quality-errors"
  description     = "Data-quality errors (overlapping sleeps, inverted heart rates, a stale source) per pipeline run."
  filter          = "${local.pipeline_events} AND jsonPayload.quality_errors:*"
  value_extractor = "EXTRACT(jsonPayload.quality_errors)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "1"
  }

  bucket_options {
    explicit_buckets {
      bounds = [1, 2, 5, 10, 25, 100]
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_logging_metric" "pipeline_records_loaded" {
  count = var.pipeline_job_logs ? 1 : 0

  project         = var.project_id
  name            = "${var.name}-pipeline-records-loaded"
  description     = "Records inserted or updated in the DuckDB store per pipeline run (0 means nothing new)."
  filter          = "${local.pipeline_events} AND jsonPayload.records_loaded:*"
  value_extractor = "EXTRACT(jsonPayload.records_loaded)"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "1"
  }

  bucket_options {
    explicit_buckets {
      bounds = [1, 10, 100, 1000, 10000]
    }
  }

  depends_on = [google_project_service.enabled]
}

# --- alerting ----------------------------------------------------------------------------

resource "google_monitoring_notification_channel" "email" {
  for_each = toset(var.alert_email_addresses)

  project      = var.project_id
  display_name = "${var.name} alerts: ${each.value}"
  type         = "email"

  labels = {
    email_address = each.value
  }

  depends_on = [google_project_service.enabled]
}

resource "google_monitoring_alert_policy" "failed_runs" {
  project               = var.project_id
  display_name          = "${var.name}: export runs are failing"
  combiner              = "OR"
  notification_channels = [for channel in google_monitoring_notification_channel.email : channel.id]
  user_labels           = var.labels

  conditions {
    display_name = "At least ${var.failed_runs_alert_threshold} failed runs in an hour"

    condition_threshold {
      filter                  = "metric.type=\"${local.user_metric}/${google_logging_metric.run_failures.name}\""
      comparison              = "COMPARISON_GT"
      threshold_value         = var.failed_runs_alert_threshold - 1
      duration                = "0s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period     = "3600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"

    content = <<-EOT
      The `${var.name}` function logged `run_finished` with `outcome=failure` at least ${var.failed_runs_alert_threshold} times in the last hour, so Cloud Scheduler's retries did not fix it.

      1. Open Logs Explorer and filter `jsonPayload.event="run_finished" AND jsonPayload.outcome="failure"`. `failure_reason` is `config` (missing or invalid settings) or `unexpected`; `error_type` is the exception class.
      2. The ERROR entry next to it holds the traceback. Error messages never reach the response body or the event.
      3. The usual cause is an expired or rotated WHOOP refresh token: re-seed the `refresh_token` secret (see the README).
    EOT
  }

  depends_on = [google_project_service.enabled]
}

resource "google_monitoring_alert_policy" "stale_data" {
  project               = var.project_id
  display_name          = "${var.name}: WHOOP data is stale"
  combiner              = "OR"
  notification_channels = [for channel in google_monitoring_notification_channel.email : channel.id]
  user_labels           = var.labels

  conditions {
    display_name = "Newest record older than ${var.max_data_age_hours} hours"

    condition_threshold {
      filter                  = "metric.type=\"${local.user_metric}/${google_logging_metric.data_age_hours.name}\""
      comparison              = "COMPARISON_GT"
      threshold_value         = var.max_data_age_hours
      duration                = "0s"
      evaluation_missing_data = "EVALUATION_MISSING_DATA_INACTIVE"

      aggregations {
        alignment_period   = "3600s"
        per_series_aligner = "ALIGN_PERCENTILE_99"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"

    content = <<-EOT
      Runs of `${var.name}` succeed, but the newest WHOOP record they fetched is older than ${var.max_data_age_hours} hours (`data_age_hours` in the `run_finished` event). A run that fetches nothing reports `days_back * 24` hours, so an empty fetch lands here too.

      Check that the strap has synced to the WHOOP app, that the WHOOP account is still authorised, and that `DAYS_BACK` covers the gap.
    EOT
  }

  lifecycle {
    precondition {
      condition     = var.max_data_age_hours < var.days_back * 24
      error_message = "max_data_age_hours must be below days_back * 24: a run that fetches nothing reports days_back * 24 hours, and the alert could never fire."
    }
  }

  depends_on = [google_project_service.enabled]
}
