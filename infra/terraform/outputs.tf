output "function_uri" {
  description = "HTTPS endpoint of the function (requires an OIDC token from the invoker account)."
  value       = google_cloudfunctions2_function.export.service_config[0].uri
}

output "runtime_service_account" {
  description = "Share the destination Drive folder with this account as Content manager."
  value       = google_service_account.runtime.email
}

output "scheduler_job" {
  description = "Run it on demand with: gcloud scheduler jobs run <name> --location <region>."
  value       = google_cloud_scheduler_job.daily.name
}

output "secret_ids" {
  description = "Secrets to populate with `gcloud secrets versions add` before the first run."
  value       = { for key, secret in google_secret_manager_secret.this : key => secret.secret_id }
}

output "source_object" {
  description = "Uploaded source archive (named by its SHA-256)."
  value       = "gs://${google_storage_bucket.source.name}/${google_storage_bucket_object.source.name}"
}

output "github_workload_identity_provider" {
  description = "Set as the GCP_WIF_PROVIDER repository variable (null when github_repository is unset)."
  value       = local.github_enabled ? google_iam_workload_identity_pool_provider.github[0].name : null
}

output "github_deployer_service_account" {
  description = "Set as the GCP_DEPLOY_SA repository variable (null when github_repository is unset)."
  value       = local.github_enabled ? google_service_account.deployer[0].email : null
}

output "webhook_url" {
  description = "Register this as the webhook URL (model version v2) in the WHOOP developer dashboard. Null unless enable_webhook is true."
  value       = var.enable_webhook ? google_cloudfunctions2_function.webhook[0].service_config[0].uri : null
}

output "webhook_service_account" {
  description = "Share the destination Drive folder with this account as Content manager. Null unless enable_webhook is true."
  value       = var.enable_webhook ? google_service_account.webhook[0].email : null
}

output "alert_policies" {
  description = "Cloud Monitoring alert policies (failed runs, stale data). Notifications go to alert_email_addresses; with none set they are visible in the console only."
  value = {
    failed_runs = google_monitoring_alert_policy.failed_runs.display_name
    stale_data  = google_monitoring_alert_policy.stale_data.display_name
  }
}
