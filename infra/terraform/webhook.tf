# Optional WHOOP webhook receiver (enable_webhook = true).
#
# Unlike the daily export, this function must be publicly invokable: WHOOP
# cannot attach a Google OIDC token to its requests. Authentication happens in
# the function instead, by verifying WHOOP's HMAC signature over the raw body
# with the app's client secret (whoop_exporter/webhook.py) before anything else
# is created or read. It is the only resource in this configuration that grants
# allUsers anything (tests/test_terraform.py pins that).
#
# It reuses the export function's source archive and secrets, but has its own
# service account and a bucket for the delivery ledger, so a compromise of one
# function does not hand over the other's identity.

locals {
  webhook_count = var.enable_webhook ? 1 : 0
}

resource "google_service_account" "webhook" {
  count = local.webhook_count

  account_id   = "${var.name}-hook"
  display_name = "WHOOP webhook receiver"
  description  = "Runs the ${var.name}-webhook Cloud Function. Share the destination Drive folder with this account."

  depends_on = [google_project_service.enabled]
}

# One tiny object per delivery (state + timestamp, never the payload). WHOOP
# retries for about an hour, so a week is ample; the lifecycle rule bounds cost.
resource "google_storage_bucket" "webhook_state" {
  count = local.webhook_count

  project  = var.project_id
  name     = "${var.project_id}-${var.name}-webhook-state"
  location = var.region

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true

  lifecycle_rule {
    condition {
      age = var.webhook_state_retention_days
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket_iam_member" "webhook_state" {
  count = local.webhook_count

  bucket = google_storage_bucket.webhook_state[0].name
  role   = "roles/storage.objectAdmin"
  member = google_service_account.webhook[0].member
}

resource "google_secret_manager_secret_iam_member" "webhook_accessor" {
  for_each = var.enable_webhook ? google_secret_manager_secret.this : {}

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.webhook[0].member
}

# The webhook refreshes the WHOOP token too, and the refresh rotates it.
resource "google_secret_manager_secret_iam_member" "webhook_version_adder" {
  count = local.webhook_count

  project   = var.project_id
  secret_id = google_secret_manager_secret.this["refresh_token"].secret_id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = google_service_account.webhook[0].member
}

resource "google_cloudfunctions2_function" "webhook" {
  count = local.webhook_count

  project     = var.project_id
  location    = var.region
  name        = "${var.name}-webhook"
  description = "WHOOP webhook receiver (source ${substr(local.source_sha256, 0, 12)})."

  build_config {
    runtime         = "python312"
    entry_point     = "whoop_webhook"
    service_account = google_service_account.build.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.source.name
      }
    }
  }

  service_config {
    # One instance, one request at a time: every delivery may refresh the WHOOP
    # token, and WHOOP rotates the refresh token on use. Bursts queue (WHOOP
    # retries anything that times out) instead of racing each other to rotate it.
    min_instance_count               = 0
    max_instance_count               = 1
    max_instance_request_concurrency = 1
    available_memory                 = "256M"
    timeout_seconds                  = 60
    ingress_settings                 = "ALLOW_ALL"
    all_traffic_on_latest_revision   = true
    service_account_email            = google_service_account.webhook[0].email

    environment_variables = {
      GDRIVE_FOLDER_ID          = var.gdrive_folder_id
      WHOOP_SECRET_ID           = google_secret_manager_secret.this["refresh_token"].secret_id
      WEBHOOK_STATE_BUCKET      = google_storage_bucket.webhook_state[0].name
      WEBHOOK_TOLERANCE_SECONDS = tostring(var.webhook_tolerance_seconds)
      GCP_PROJECT_ID            = var.project_id
    }

    secret_environment_variables {
      key        = "WHOOP_CLIENT_ID"
      project_id = var.project_id
      secret     = google_secret_manager_secret.this["client_id"].secret_id
      version    = "latest"
    }

    secret_environment_variables {
      key        = "WHOOP_CLIENT_SECRET"
      project_id = var.project_id
      secret     = google_secret_manager_secret.this["client_secret"].secret_id
      version    = "latest"
    }
  }

  depends_on = [
    google_project_iam_member.build,
    google_secret_manager_secret_iam_member.webhook_accessor,
    google_storage_bucket_iam_member.webhook_state,
  ]
}

# Public by necessity; see the header. Cloud Run IAM only decides who may reach
# the container, and the function rejects anything without a valid signature.
resource "google_cloud_run_service_iam_member" "webhook_public" {
  count = local.webhook_count

  project  = var.project_id
  location = google_cloudfunctions2_function.webhook[0].location
  service  = google_cloudfunctions2_function.webhook[0].name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
