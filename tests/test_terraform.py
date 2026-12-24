"""Static checks that keep infra/terraform in step with the Python code.

``terraform validate`` (run in CI) proves the configuration is well-formed for
the provider. These tests cover what it cannot: that the function Terraform
deploys is configured the way ``whoop_exporter.config`` expects, and that a few
security invariants hold (no secret values or service-account keys in state, no
public invoker).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import hcl2
import pytest

import main
from health_pipeline import observability as pipeline_obs
from whoop_exporter import config
from whoop_exporter import observability as obs

TF_DIR = Path(__file__).resolve().parent.parent / "infra" / "terraform"
CI_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def _unquote(value: Any) -> Any:
    """python-hcl2 keeps the quotes on string literals and block labels; drop them."""
    if isinstance(value, str) and len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def _normalize(node: Any) -> Any:
    if isinstance(node, dict):
        return {_unquote(k): _normalize(v) for k, v in node.items() if k != "__is_block__"}
    if isinstance(node, list):
        return [_normalize(v) for v in node]
    return _unquote(node)


@pytest.fixture(scope="module")
def tf() -> dict[str, Any]:
    """All .tf files merged into {"resource": {type: {name: body}}, "variable": {...}, ...}."""
    merged: dict[str, dict[str, Any]] = {}
    for path in sorted(TF_DIR.glob("*.tf")):
        with path.open(encoding="utf-8") as fh:
            doc = _normalize(hcl2.load(fh))
        for block_type, entries in doc.items():
            target = merged.setdefault(block_type, {})
            for entry in entries:
                for key, body in entry.items():
                    if block_type == "resource":
                        for name, resource in body.items():
                            target.setdefault(key, {})[name] = resource
                    else:
                        target[key] = body
    return merged


@pytest.fixture(scope="module")
def tf_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(TF_DIR.glob("*.tf")))


@pytest.fixture(scope="module")
def function(tf: dict[str, Any]) -> dict[str, Any]:
    return tf["resource"]["google_cloudfunctions2_function"]["export"]


def _service_config(function: dict[str, Any]) -> dict[str, Any]:
    return function["service_config"][0]


def test_every_file_parses_and_declares_the_core_resources(tf: dict[str, Any]) -> None:
    resources = tf["resource"]
    for kind in (
        "google_cloudfunctions2_function",
        "google_cloud_scheduler_job",
        "google_secret_manager_secret",
        "google_service_account",
        "google_cloud_run_service_iam_member",
    ):
        assert kind in resources, kind


def test_entry_point_exists_in_main(function: dict[str, Any]) -> None:
    entry_point = function["build_config"][0]["entry_point"]
    assert callable(getattr(main, entry_point, None))


def test_runtime_is_a_python_version_ci_tests(function: dict[str, Any]) -> None:
    runtime = function["build_config"][0]["runtime"]
    match = re.fullmatch(r"python3(\d+)", runtime)
    assert match, runtime
    assert f'"3.{match.group(1)}"' in CI_WORKFLOW.read_text(encoding="utf-8")


def test_function_env_satisfies_load_settings(function: dict[str, Any]) -> None:
    """The env Terraform sets must be exactly what the Cloud Function path requires."""
    service = _service_config(function)
    plain = set(service["environment_variables"])
    secret = {block["key"] for block in service["secret_environment_variables"]}
    assert not plain & secret, "a variable is set both as plain env and as a secret"

    env = {key: "x" for key in plain | secret}
    env["DAYS_BACK"] = "7"
    env["WHOOP_SECRET_ID"] = "custom-secret"
    settings = config.load_settings(env, Path("/nonexistent.json"), require_drive_folder=True)
    assert settings.whoop_secret_id == "custom-secret"

    # Every required key is set, and credentials only ever arrive as secrets.
    for missing in ("WHOOP_CLIENT_ID", "WHOOP_CLIENT_SECRET", "GDRIVE_FOLDER_ID"):
        partial = {k: v for k, v in env.items() if k != missing}
        with pytest.raises(config.ConfigError, match=missing):
            config.load_settings(partial, Path("/nonexistent.json"), require_drive_folder=True)
    assert {"WHOOP_CLIENT_ID", "WHOOP_CLIENT_SECRET"} <= secret


def test_refresh_token_secret_wiring(tf: dict[str, Any], function: dict[str, Any]) -> None:
    secret_ids = tf["variable"]["secret_ids"]["default"]
    assert secret_ids["refresh_token"] == config.DEFAULT_WHOOP_SECRET_ID

    env = _service_config(function)["environment_variables"]
    assert 'this["refresh_token"]' in env["WHOOP_SECRET_ID"]

    # The function may add versions (token rotation) to the refresh-token secret only.
    adder = tf["resource"]["google_secret_manager_secret_iam_member"]["runtime_version_adder"]
    assert adder["role"] == "roles/secretmanager.secretVersionAdder"
    assert 'this["refresh_token"]' in adder["secret_id"]


def test_days_back_validation_matches_the_function(tf: dict[str, Any]) -> None:
    condition = tf["variable"]["days_back"]["validation"][0]["condition"]
    assert ">= 1" in condition and "<= 365" in condition
    assert tf["variable"]["days_back"]["default"] == config.DEFAULT_DAYS_BACK
    creds = {"WHOOP_CLIENT_ID": "a", "WHOOP_CLIENT_SECRET": "b"}
    no_file = Path("/nonexistent.json")
    assert config.load_settings({**creds, "DAYS_BACK": "365"}, no_file).days_back == 365
    with pytest.raises(config.ConfigError):
        config.load_settings({**creds, "DAYS_BACK": "366"}, no_file)


def test_single_instance_prevents_concurrent_token_rotation(function: dict[str, Any]) -> None:
    service = _service_config(function)
    assert service["max_instance_count"] == 1
    assert service["max_instance_request_concurrency"] == 1


def test_function_runs_as_dedicated_accounts(function: dict[str, Any]) -> None:
    assert "google_service_account.runtime" in _service_config(function)["service_account_email"]
    assert "google_service_account.build" in function["build_config"][0]["service_account"]


def test_scheduler_authenticates_and_retries(tf: dict[str, Any]) -> None:
    job = tf["resource"]["google_cloud_scheduler_job"]["daily"]
    target = job["http_target"][0]
    assert "google_service_account.invoker" in target["oidc_token"][0]["service_account_email"]
    assert 1 <= job["retry_config"][0]["retry_count"] <= 5  # Cloud Scheduler's limit

    invoker = tf["resource"]["google_cloud_run_service_iam_member"]["invoker"]
    assert invoker["role"] == "roles/run.invoker"
    assert "google_service_account.invoker" in invoker["member"]


@pytest.mark.parametrize(
    "forbidden",
    [
        # Secret values would sit in plain text in the state file.
        "google_secret_manager_secret_version",
        # Long-lived keys are what Workload Identity Federation replaces.
        "google_service_account_key",
        # Any Google account, not just ours.
        "allAuthenticatedUsers",
    ],
)
def test_security_invariants(tf_text: str, forbidden: str) -> None:
    assert forbidden not in tf_text


def test_only_the_webhook_receiver_is_public(tf: dict[str, Any]) -> None:
    """WHOOP cannot send a Google token, so exactly one binding grants allUsers.

    The export function stays private, and the public one must be the webhook
    (which authenticates by HMAC signature in code, not by IAM).
    """
    public = {
        name: body
        for name, body in tf["resource"]["google_cloud_run_service_iam_member"].items()
        if body["member"] == "allUsers"
    }
    assert set(public) == {"webhook_public"}
    assert "google_cloudfunctions2_function.webhook" in public["webhook_public"]["service"]
    assert public["webhook_public"]["role"] == "roles/run.invoker"
    for path in TF_DIR.glob("*.tf"):
        if path.name != "webhook.tf":
            assert "allUsers" not in path.read_text(encoding="utf-8"), path.name


def test_webhook_is_opt_in(tf: dict[str, Any]) -> None:
    assert tf["variable"]["enable_webhook"]["default"] is False
    webhook_resources = {
        ("google_service_account", "webhook"),
        ("google_storage_bucket", "webhook_state"),
        ("google_storage_bucket_iam_member", "webhook_state"),
        ("google_secret_manager_secret_iam_member", "webhook_version_adder"),
        ("google_cloudfunctions2_function", "webhook"),
        ("google_cloud_run_service_iam_member", "webhook_public"),
    }
    for kind, name in webhook_resources:
        assert "enable_webhook" in str(
            tf["resource"][kind][name]["count"]
        ) or "webhook_count" in str(tf["resource"][kind][name]["count"]), (kind, name)
    accessor = tf["resource"]["google_secret_manager_secret_iam_member"]["webhook_accessor"]
    assert "enable_webhook" in str(accessor["for_each"])


@pytest.fixture(scope="module")
def webhook_function(tf: dict[str, Any]) -> dict[str, Any]:
    return tf["resource"]["google_cloudfunctions2_function"]["webhook"]


def test_webhook_entry_point_exists_in_main(webhook_function: dict[str, Any]) -> None:
    entry_point = webhook_function["build_config"][0]["entry_point"]
    assert entry_point != "trigger_upload"
    assert callable(getattr(main, entry_point, None))


def test_webhook_env_satisfies_load_settings(webhook_function: dict[str, Any]) -> None:
    service = _service_config(webhook_function)
    plain = set(service["environment_variables"])
    secret = {block["key"] for block in service["secret_environment_variables"]}
    assert not plain & secret
    # The signing key is the client secret, so it must arrive as a secret.
    assert {"WHOOP_CLIENT_ID", "WHOOP_CLIENT_SECRET"} <= secret

    env = {key: "x" for key in plain | secret}
    env["WEBHOOK_TOLERANCE_SECONDS"] = "300"
    no_file = Path("/nonexistent.json")
    settings = config.load_settings(
        env, no_file, require_drive_folder=True, require_webhook_bucket=True
    )
    assert settings.webhook_state_bucket == "x"
    for missing in ("WHOOP_CLIENT_SECRET", "GDRIVE_FOLDER_ID", "WEBHOOK_STATE_BUCKET"):
        partial = {k: v for k, v in env.items() if k != missing}
        with pytest.raises(config.ConfigError, match=missing):
            config.load_settings(
                partial, no_file, require_drive_folder=True, require_webhook_bucket=True
            )


def test_webhook_tolerance_validation_matches_the_function(tf: dict[str, Any]) -> None:
    variable = tf["variable"]["webhook_tolerance_seconds"]
    assert variable["default"] == config.DEFAULT_WEBHOOK_TOLERANCE_SECONDS
    assert ">= 30" in variable["validation"][0]["condition"]
    assert "<= 3600" in variable["validation"][0]["condition"]


def test_webhook_serialises_token_rotation(webhook_function: dict[str, Any]) -> None:
    service = _service_config(webhook_function)
    assert service["max_instance_count"] == 1
    assert service["max_instance_request_concurrency"] == 1


def test_webhook_has_its_own_identity_and_bucket(
    tf: dict[str, Any], webhook_function: dict[str, Any]
) -> None:
    assert (
        "google_service_account.webhook"
        in _service_config(webhook_function)["service_account_email"]
    )
    iam = tf["resource"]["google_storage_bucket_iam_member"]["webhook_state"]
    assert iam["role"] == "roles/storage.objectAdmin"
    assert "google_service_account.webhook" in iam["member"]
    bucket = tf["resource"]["google_storage_bucket"]["webhook_state"]
    assert bucket["public_access_prevention"] == "enforced"
    assert bucket["uniform_bucket_level_access"] is True
    assert bucket["lifecycle_rule"][0]["action"][0]["type"] == "Delete"
    adder = tf["resource"]["google_secret_manager_secret_iam_member"]["webhook_version_adder"]
    assert adder["role"] == "roles/secretmanager.secretVersionAdder"
    assert 'this["refresh_token"]' in adder["secret_id"]


def test_workload_identity_is_pinned_to_one_repository(tf: dict[str, Any]) -> None:
    provider = tf["resource"]["google_iam_workload_identity_pool_provider"]["github"]
    assert "assertion.repository ==" in provider["attribute_condition"]
    assert provider["oidc"][0]["issuer_uri"] == "https://token.actions.githubusercontent.com"


# --- observability: log-based metrics and alert policies ---------------------------------------


def _expr(value: Any) -> str:
    """python-hcl2 wraps a bare expression as ``${...}``; unwrap it for comparison."""
    text = str(value)
    return text[2:-1] if text.startswith("${") and text.endswith("}") else text


def _expand(tf: dict[str, Any], text: str) -> str:
    """Resolve ``${local.NAME}`` references and HCL string escapes in a metric filter."""
    locals_ = {k: v.replace('\\"', '"') for k, v in tf["locals"].items() if isinstance(v, str)}
    text = text.replace('\\"', '"')
    for name, value in locals_.items():
        text = text.replace("${local." + name + "}", value)
    return text


def _clause(field: str, value: str) -> str:
    return f'jsonPayload.{field}="{value}"'


def test_every_metric_filter_selects_the_event_the_function_logs(tf: dict[str, Any]) -> None:
    metrics = tf["resource"]["google_logging_metric"]
    export_metrics = ("run_failures", "data_age_hours", "records", "run_duration")
    for name in export_metrics:
        flt = _expand(tf, metrics[name]["filter"])
        assert _clause(obs.EVENT_FIELD, obs.EVENT_RUN_FINISHED) in flt, name
        assert _clause(obs.JOB_FIELD, obs.JOB_EXPORT) in flt, name
        assert "${" not in flt, f"{name}: unresolved reference in {flt}"
    assert _clause(obs.OUTCOME_FIELD, obs.OUTCOME_FAILURE) in _expand(
        tf, metrics["run_failures"]["filter"]
    )
    for name in ("data_age_hours", "records"):
        assert _clause(obs.OUTCOME_FIELD, obs.OUTCOME_SUCCESS) in _expand(
            tf, metrics[name]["filter"]
        )


@pytest.mark.parametrize(
    ("metric", "field"),
    [
        ("data_age_hours", obs.DATA_AGE_FIELD),
        ("records", obs.RECORDS_FIELD),
        ("run_duration", obs.DURATION_FIELD),
        ("pipeline_records_loaded", "records_loaded"),
        ("pipeline_quality_errors", "quality_errors"),
    ],
)
def test_distribution_metrics_extract_fields_the_code_emits(
    tf: dict[str, Any], metric: str, field: str
) -> None:
    body = tf["resource"]["google_logging_metric"][metric]
    assert body["value_extractor"] == f"EXTRACT(jsonPayload.{field})"
    assert f"jsonPayload.{field}:*" in body["filter"]  # only lines that carry it
    assert body["metric_descriptor"][0]["value_type"] == "DISTRIBUTION"
    assert body["bucket_options"][0]["explicit_buckets"][0]["bounds"]


def test_the_extracted_fields_exist_in_a_real_event() -> None:
    from datetime import UTC, datetime

    ok = obs.RunMetrics.success(
        {
            "cycles": [{"start": "2026-01-01T00:00:00Z"}],
            "recovery": [],
            "sleep": [],
            "workouts": [],
        },
        duration_seconds=1,
        now=datetime(2026, 1, 2, tzinfo=UTC),
        days_back=7,
    ).fields()
    for field in (obs.EVENT_FIELD, obs.JOB_FIELD, obs.OUTCOME_FIELD, obs.DATA_AGE_FIELD):
        assert field in ok
    assert obs.RECORDS_FIELD in ok and obs.DURATION_FIELD in ok
    failed = obs.RunMetrics.failure(RuntimeError(), duration_seconds=1, reason="x").fields()
    assert failed[obs.OUTCOME_FIELD] == obs.OUTCOME_FAILURE


def test_pipeline_metrics_match_the_pipeline_event_and_are_opt_in(tf: dict[str, Any]) -> None:
    assert tf["variable"]["pipeline_job_logs"]["default"] is False
    metrics = tf["resource"]["google_logging_metric"]
    for name in ("pipeline_quality_errors", "pipeline_records_loaded"):
        assert "pipeline_job_logs" in str(metrics[name]["count"])
        flt = _expand(tf, metrics[name]["filter"])
        assert _clause(pipeline_obs.JOB_FIELD, pipeline_obs.JOB_PIPELINE) in flt
        assert _clause(pipeline_obs.EVENT_FIELD, pipeline_obs.EVENT_RUN_FINISHED) in flt
        assert _clause(pipeline_obs.OUTCOME_FIELD, pipeline_obs.OUTCOME_SUCCESS) in flt
    fields = pipeline_obs.RunMetrics("success", 1.0, data_age_hours=1.0).fields()
    assert {"records_loaded", "quality_errors", "quality_warnings", "data_age_hours"} <= set(fields)


@pytest.fixture(scope="module")
def failed_runs(tf: dict[str, Any]) -> dict[str, Any]:
    return tf["resource"]["google_monitoring_alert_policy"]["failed_runs"]


@pytest.fixture(scope="module")
def stale_data(tf: dict[str, Any]) -> dict[str, Any]:
    return tf["resource"]["google_monitoring_alert_policy"]["stale_data"]


def _condition(policy: dict[str, Any]) -> dict[str, Any]:
    return policy["conditions"][0]["condition_threshold"][0]


def test_alert_policies_watch_the_log_based_metrics(
    failed_runs: dict[str, Any], stale_data: dict[str, Any]
) -> None:
    assert "google_logging_metric.run_failures.name" in _condition(failed_runs)["filter"]
    assert "google_logging_metric.data_age_hours.name" in _condition(stale_data)["filter"]
    for policy in (failed_runs, stale_data):
        assert "logging.googleapis.com/user" in str(policy) or "local.user_metric" in str(policy)
        assert "email" in policy["notification_channels"]


def test_failed_runs_alert_tolerates_what_the_scheduler_retries(
    tf: dict[str, Any], failed_runs: dict[str, Any]
) -> None:
    threshold = tf["variable"]["failed_runs_alert_threshold"]["default"]
    retries = tf["resource"]["google_cloud_scheduler_job"]["daily"]["retry_config"][0][
        "retry_count"
    ]
    # One transient failure that the retry fixes must not page; a run that fails every
    # attempt (1 + retries) must.
    assert 2 <= threshold <= retries + 1
    condition = _condition(failed_runs)
    assert _expr(condition["threshold_value"]) == "var.failed_runs_alert_threshold - 1"
    assert condition["comparison"] == "COMPARISON_GT"
    assert condition["aggregations"][0]["per_series_aligner"] == "ALIGN_SUM"


def test_stale_data_alert_can_actually_fire(tf: dict[str, Any], stale_data: dict[str, Any]) -> None:
    days_back = tf["variable"]["days_back"]["default"]
    threshold = tf["variable"]["max_data_age_hours"]["default"]
    # A run that fetches nothing reports days_back * 24 hours (RunMetrics.success).
    assert threshold < days_back * 24
    assert _expr(_condition(stale_data)["threshold_value"]) == "var.max_data_age_hours"
    precondition = stale_data["lifecycle"][0]["precondition"][0]
    assert "var.max_data_age_hours < var.days_back * 24" in precondition["condition"]

    from datetime import UTC, datetime

    empty = {"cycles": [], "recovery": [], "sleep": [], "workouts": []}
    age = obs.RunMetrics.success(
        empty, duration_seconds=1, now=datetime(2026, 1, 1, tzinfo=UTC), days_back=days_back
    ).data_age_hours
    assert age is not None and age > threshold


@pytest.mark.parametrize("policy", ["failed_runs", "stale_data"])
def test_sparse_daily_metrics_do_not_leave_incidents_open(tf: dict[str, Any], policy: str) -> None:
    """One data point a day: a missing point must read as 'fine', and incidents must auto-close."""
    body = tf["resource"]["google_monitoring_alert_policy"][policy]
    assert _condition(body)["evaluation_missing_data"] == "EVALUATION_MISSING_DATA_INACTIVE"
    assert body["alert_strategy"][0]["auto_close"] == "86400s"


def test_alert_email_validation_accepts_addresses_and_rejects_junk(tf: dict[str, Any]) -> None:
    variable = tf["variable"]["alert_email_addresses"]
    assert variable["default"] == []
    pattern = re.search(r'regex\("(.+?)", address\)', variable["validation"][0]["condition"])
    assert pattern
    regex = re.compile(pattern.group(1).replace("\\\\", "\\"))
    assert regex.match("sid@example.com")
    for junk in ("sid", "sid@", "@example.com", "a b@example.com", "a@b@c"):
        assert not regex.match(junk), junk


def test_monitoring_apis_and_deployer_roles_are_provisioned(
    tf: dict[str, Any], tf_text: str
) -> None:
    for api in ("monitoring.googleapis.com", "logging.googleapis.com"):
        assert f'"{api}"' in tf_text
    for role in (
        "roles/logging.configWriter",
        "roles/monitoring.alertPolicyEditor",
        "roles/monitoring.notificationChannelEditor",
    ):
        assert f'"{role}"' in tf_text, role
    # Metrics and alerts must wait for their APIs.
    for kind in ("google_logging_metric", "google_monitoring_alert_policy"):
        for name, body in tf["resource"][kind].items():
            assert "google_project_service.enabled" in str(body["depends_on"]), (kind, name)


def test_both_functions_know_their_project_for_trace_correlation(
    function: dict[str, Any], webhook_function: dict[str, Any]
) -> None:
    for fn in (function, webhook_function):
        env = _service_config(fn)["environment_variables"]
        assert _expr(env["GCP_PROJECT_ID"]) == "var.project_id"
    # The name main.py reads.
    assert "GCP_PROJECT_ID" in Path(main.__file__).read_text(encoding="utf-8")


def test_the_alerting_output_does_not_expose_channel_addresses(tf: dict[str, Any]) -> None:
    value = str(tf["output"]["alert_policies"]["value"])
    assert "email" not in value
