"""Google Cloud Function entry point (HTTP, invoked by Cloud Scheduler).

Configuration comes from environment variables set at deploy time; the WHOOP
refresh token lives in Secret Manager. See README.md for deployment.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime

import functions_framework

from whoop_exporter.client import WhoopClient
from whoop_exporter.config import ConfigError, load_settings
from whoop_exporter.drive import export_filename, serialize_export, upsert_json
from whoop_exporter.gcp import (
    SecretManagerRefreshTokenStore,
    default_project_id,
    drive_service_from_default_credentials,
    get_access_token,
)
from whoop_exporter.ledger import GcsDeliveryLedger
from whoop_exporter.observability import (
    REASON_CONFIG,
    REASON_UNEXPECTED,
    RunMetrics,
    configure_logging,
    set_trace_context,
)
from whoop_exporter.summary import format_summary_line
from whoop_exporter.webhook import DriveRecordSink, WebhookHandler

# JSON lines on Cloud Run / Cloud Functions (K_SERVICE is set there), plain text locally;
# LOG_FORMAT=json|text overrides. See whoop_exporter/observability.py.
configure_logging()
logger = logging.getLogger("whoop_exporter.function")


def _trace_request(request) -> None:
    """Tag this request's log lines with its Cloud Trace id (no network calls)."""
    headers = getattr(request, "headers", None) or {}
    project = os.environ.get("GCP_PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT")
    set_trace_context(headers.get("X-Cloud-Trace-Context"), project)


def run_export() -> str:
    """Fetch, upload and return the Drive file id. Raises on any failure.

    Whatever happens, the run ends by logging one ``run_finished`` event
    (:class:`whoop_exporter.observability.RunMetrics`): the log-based metrics and
    alerts in ``infra/terraform/observability.tf`` are built on it.
    """
    started = time.monotonic()
    try:
        file_id, data, days_back = _export()
    except ConfigError as exc:
        RunMetrics.failure(
            exc, duration_seconds=time.monotonic() - started, reason=REASON_CONFIG
        ).log(logger)
        raise
    except Exception as exc:
        RunMetrics.failure(
            exc, duration_seconds=time.monotonic() - started, reason=REASON_UNEXPECTED
        ).log(logger)
        raise
    RunMetrics.success(
        data,
        duration_seconds=time.monotonic() - started,
        now=datetime.now(UTC),
        days_back=days_back,
    ).log(logger)
    return file_id


def _export() -> tuple[str, dict, int]:
    """Fetch and upload; returns the Drive file id, the export document and the window."""
    settings = load_settings(require_drive_folder=True)
    project_id = default_project_id()
    logger.info("Project %s: fetching %d days of WHOOP data", project_id, settings.days_back)

    store = SecretManagerRefreshTokenStore(project_id, settings.whoop_secret_id)
    client = WhoopClient(get_access_token(settings, store))
    data = client.fetch_export(settings.days_back)
    for day in sorted(data["summary"], reverse=True):
        logger.info(format_summary_line(day, data["summary"][day]))

    folder_id = settings.gdrive_folder_id
    if not folder_id:  # unreachable: require_drive_folder=True; narrows the type
        raise ConfigError("GDRIVE_FOLDER_ID is required")
    file_id, _ = upsert_json(
        drive_service_from_default_credentials(),
        folder_id,
        export_filename(datetime.now(UTC).date()),
        serialize_export(data),
    )
    return file_id, data, settings.days_back


@functions_framework.http
def trigger_upload(request):
    """HTTP handler. Returns 200 on success, 500 (so Scheduler retries) on failure."""
    _trace_request(request)
    try:
        file_id = run_export()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return f"Configuration error: {exc}", 500
    except Exception:
        logger.exception("Export failed")
        return "Export failed; see logs", 500
    return f"OK: WhoopExport uploaded (Drive file id={file_id})", 200


def storage_bucket(name: str):
    """Cloud Storage bucket handle (imported lazily: only the webhook needs it)."""
    from google.cloud import storage

    return storage.Client().bucket(name)


def build_webhook_handler() -> WebhookHandler:
    """Wire the webhook handler from the environment.

    Only configuration is read here; every client (Cloud Storage, Drive, the
    WHOOP token refresh) is created lazily, after the signature has verified.
    """
    settings = load_settings(require_drive_folder=True, require_webhook_bucket=True)
    folder_id = settings.gdrive_folder_id or ""
    bucket_name = settings.webhook_state_bucket or ""

    def ledger():
        return GcsDeliveryLedger(storage_bucket(bucket_name))

    def sink():
        return DriveRecordSink(drive_service_from_default_credentials(), folder_id)

    def client():
        store = SecretManagerRefreshTokenStore(default_project_id(), settings.whoop_secret_id)
        return WhoopClient(get_access_token(settings, store))

    return WebhookHandler(
        secret=settings.whoop_client_secret,
        ledger_factory=ledger,
        sink_factory=sink,
        client_factory=client,
        tolerance_seconds=settings.webhook_tolerance_seconds,
    )


@functions_framework.http
def whoop_webhook(request):
    """HTTP handler for WHOOP webhooks (public URL; authenticated by HMAC signature).

    200 = handled or deliberately ignored, 401/400 = reject without retry value,
    5xx = WHOOP should redeliver.
    """
    _trace_request(request)
    try:
        handler = build_webhook_handler()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return "Configuration error", 500
    response = handler.handle(request.method, request.headers, request.get_data())
    return response.message, response.status
