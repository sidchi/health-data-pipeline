"""Structured logging and the ``run_finished`` event of the Cloud Function."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import main
from whoop_exporter import observability as obs

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
def root_logging():
    """Let a test reconfigure the root logger without breaking pytest's capture."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


@pytest.fixture(autouse=True)
def no_trace():
    obs.set_trace_context(None, None)
    yield
    obs.set_trace_context(None, None)


def _format(message: str = "hello", level: int = logging.INFO, **extra: Any) -> dict[str, Any]:
    record = logging.LogRecord("whoop.test", level, __file__, 1, message, (), None)
    record.__dict__.update(extra)
    line = obs.JsonFormatter().format(record)
    assert "\n" not in line, "Cloud Logging needs one JSON object per line"
    return json.loads(line)


# --- the formatter -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "severity"),
    [
        (logging.DEBUG, "DEBUG"),
        (logging.INFO, "INFO"),
        (logging.WARNING, "WARNING"),
        (logging.ERROR, "ERROR"),
        (logging.CRITICAL, "CRITICAL"),
        (25, "DEFAULT"),  # a custom level Cloud Logging has no name for
    ],
)
def test_severity_uses_cloud_logging_names(level: int, severity: str) -> None:
    assert _format(level=level)["severity"] == severity


def test_core_fields_and_extras_are_top_level() -> None:
    entry = _format("fetched", records_total=3, job="whoop_export")
    assert entry["message"] == "fetched"
    assert entry["logger"] == "whoop.test"
    assert entry["records_total"] == 3
    assert entry["job"] == "whoop_export"
    assert entry["time"].endswith("+00:00")


def test_message_arguments_are_interpolated() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "%d of %s", (2, "five"), None)
    assert json.loads(obs.JsonFormatter().format(record))["message"] == "2 of five"


def test_extras_cannot_overwrite_the_fields_the_formatter_owns() -> None:
    entry = _format("real", severity="CRITICAL", time="never", logger="spoof")
    assert entry["severity"] == "INFO"
    assert entry["time"] != "never"
    assert entry["logger"] == "whoop.test"
    assert entry["message"] == "real"


def test_unserialisable_values_are_stringified_not_dropped() -> None:
    entry = _format("odd", when=NOW, thing=object())
    assert entry["when"] == str(NOW)
    assert entry["thing"].startswith("<object object at")


def test_non_ascii_survives() -> None:
    assert _format("récupération ✓")["message"] == "récupération ✓"


def test_exception_traceback_is_appended_to_the_message() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    entry = json.loads(obs.JsonFormatter().format(record))
    first, *rest = entry["message"].split("\n")
    assert first == "failed"
    assert "Traceback (most recent call last)" in "\n".join(rest)
    assert "RuntimeError: boom" in entry["message"]  # what Error Reporting groups on
    assert "\n" not in obs.JsonFormatter().format(record)


# --- trace correlation ---------------------------------------------------------------------


def test_trace_context_adds_the_trace_field() -> None:
    trace_id = "0123456789abcdef0123456789ABCDEF"
    obs.set_trace_context(f"{trace_id}/9876;o=1", "my-project")
    assert _format()[obs.TRACE_KEY] == f"projects/my-project/traces/{trace_id.lower()}"


@pytest.mark.parametrize(
    ("header", "project"),
    [
        (None, "p"),
        ("", "p"),
        ("not-a-trace/1;o=1", "p"),
        ("0123456789abcdef0123456789abcdef/1", None),  # no project: cannot build the resource name
        ("0123456789abcdef0123456789abcdeg/1", "p"),  # not hex
    ],
)
def test_malformed_trace_context_is_ignored(header: str | None, project: str | None) -> None:
    obs.set_trace_context("0123456789abcdef0123456789abcdef/1", "p")
    obs.set_trace_context(header, project)
    assert obs.TRACE_KEY not in _format()


# --- configure_logging -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({"K_SERVICE": "whoop-export"}, True),
        ({"CLOUD_RUN_JOB": "pipeline"}, True),
        ({"K_SERVICE": "x", "LOG_FORMAT": "text"}, False),  # explicit wins
        ({"LOG_FORMAT": "JSON"}, True),
        ({"LOG_FORMAT": " json "}, True),
        ({"LOG_FORMAT": "yaml"}, False),
    ],
)
def test_wants_json(env: dict[str, str], expected: bool) -> None:
    assert obs.wants_json(env) is expected


def test_configure_logging_is_idempotent_and_replaces_other_handlers(root_logging) -> None:
    root_logging.addHandler(logging.StreamHandler(io.StringIO()))  # e.g. functions-framework's
    stream = io.StringIO()
    obs.configure_logging(json_logs=True, stream=stream)
    obs.configure_logging(json_logs=True, stream=stream)
    assert len(root_logging.handlers) == 1

    logging.getLogger("whoop.test").info("once", extra={"records_total": 1})
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["records_total"] == 1


def test_text_format_stays_human_readable(root_logging) -> None:
    stream = io.StringIO()
    obs.configure_logging(json_logs=False, stream=stream)
    logging.getLogger("whoop.test").warning("careful")
    assert stream.getvalue() == "WARNING whoop.test careful\n"


# --- data age ------------------------------------------------------------------------------


def test_newest_record_time_looks_at_starts_and_ends_across_collections() -> None:
    export = {
        "cycles": [{"start": "2026-01-09T06:00:00.000Z", "end": None}],  # still open
        "sleep": [{"start": "2026-01-09T22:00:00Z", "end": "2026-01-10T06:30:00+00:00"}],
        "workouts": [{"start": "2026-01-08T10:00:00Z", "end": "2026-01-08T11:00:00Z"}],
        "recovery": [{"created_at": "2027-01-01T00:00:00Z"}],  # not a record time
    }
    assert obs.newest_record_time(export) == datetime(2026, 1, 10, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize("junk", [None, "", "yesterday", 12, "2026-13-45T00:00:00Z"])
def test_unparseable_timestamps_are_skipped(junk: Any) -> None:
    assert obs.newest_record_time({"sleep": [{"start": junk, "end": junk}]}) is None


def test_naive_timestamps_are_read_as_utc() -> None:
    export = {"sleep": [{"start": "2026-01-10T06:00:00"}]}
    assert obs.newest_record_time(export) == datetime(2026, 1, 10, 6, tzinfo=UTC)


# --- RunMetrics ----------------------------------------------------------------------------


def _export(newest: datetime | None) -> dict[str, Any]:
    sleep = [{"start": (newest - timedelta(hours=8)).isoformat(), "end": newest.isoformat()}]
    return {
        "cycles": [{"start": "2026-01-09T00:00:00Z"}] * 2,
        "recovery": [{}],
        "sleep": sleep if newest else [],
        "workouts": [],
    }


def test_success_fields() -> None:
    newest = NOW - timedelta(hours=5, minutes=30)
    metrics = obs.RunMetrics.success(
        _export(newest), duration_seconds=4.56789, now=NOW, days_back=7
    )
    assert metrics.fields() == {
        "event": "run_finished",
        "job": "whoop_export",
        "outcome": "success",
        "duration_seconds": 4.568,
        "records": {"cycles": 2, "recovery": 1, "sleep": 1, "workouts": 0},
        "records_total": 4,
        "data_age_hours": 5.5,
    }


def test_data_age_never_goes_negative_for_a_record_from_the_future() -> None:
    export = _export(NOW + timedelta(hours=3))
    export["cycles"] = []
    assert obs.RunMetrics.success(export, duration_seconds=1, now=NOW, days_back=7).fields()[
        "data_age_hours"
    ] == pytest.approx(0)


def test_an_empty_fetch_reports_the_window_as_its_age() -> None:
    empty = {"cycles": [], "recovery": [], "sleep": [], "workouts": []}
    fields = obs.RunMetrics.success(empty, duration_seconds=1, now=NOW, days_back=7).fields()
    assert fields["records_total"] == 0
    assert fields["data_age_hours"] == 7 * 24


def test_failure_carries_the_class_name_and_never_the_message() -> None:
    metrics = obs.RunMetrics.failure(
        ValueError("refresh_token=SECRET-123"), duration_seconds=2, reason=obs.REASON_UNEXPECTED
    )
    fields = metrics.fields()
    assert fields == {
        "event": "run_finished",
        "job": "whoop_export",
        "outcome": "failure",
        "duration_seconds": 2,
        "failure_reason": "unexpected",
        "error_type": "ValueError",
    }
    assert "SECRET" not in json.dumps(fields)


def test_log_emits_one_event_at_the_right_severity(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("whoop.metrics")
    ok = obs.RunMetrics.success(_export(NOW), duration_seconds=1, now=NOW, days_back=7)
    bad = obs.RunMetrics.failure(RuntimeError("x"), duration_seconds=1, reason="unexpected")
    with caplog.at_level(logging.INFO, logger="whoop.metrics"):
        ok.log(logger)
        bad.log(logger)
    (first, second) = caplog.records
    assert (first.levelno, first.outcome) == (logging.INFO, "success")
    assert (second.levelno, second.outcome) == (logging.ERROR, "failure")
    assert "RuntimeError" in second.getMessage()


# --- the Cloud Function ----------------------------------------------------------------------


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    for key, value in {
        "WHOOP_CLIENT_ID": "cid",
        "WHOOP_CLIENT_SECRET": "cs",
        "GDRIVE_FOLDER_ID": "folder",
        "WHOOP_EXPORTER_CONFIG": "/nonexistent.json",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main, "default_project_id", lambda: "proj")
    monkeypatch.setattr(main, "SecretManagerRefreshTokenStore", lambda p, s: (p, s))
    monkeypatch.setattr(main, "get_access_token", lambda settings, store: "tok")
    monkeypatch.setattr(main, "drive_service_from_default_credentials", lambda: "svc")
    monkeypatch.setattr(main, "upsert_json", lambda *args: ("file-1", True))


def _events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == "run_finished"]


def test_a_successful_run_logs_exactly_one_success_event(wired, monkeypatch, caplog) -> None:
    class Client:
        def __init__(self, token: str) -> None:
            pass

        def fetch_export(self, days: int) -> dict[str, Any]:
            export = _export(datetime.now(UTC) - timedelta(hours=2))
            export["summary"] = {"2026-01-09": {}}
            assert days == 3
            return export

    monkeypatch.setattr(main, "WhoopClient", Client)
    monkeypatch.setenv("DAYS_BACK", "3")
    with caplog.at_level(logging.INFO):
        assert main.run_export() == "file-1"
    (event,) = _events(caplog)
    assert event.outcome == "success"
    assert event.records_total == 4
    assert 1.9 < event.data_age_hours < 2.1
    assert event.duration_seconds >= 0


def test_a_configuration_error_is_logged_as_a_config_failure(wired, monkeypatch, caplog) -> None:
    monkeypatch.delenv("GDRIVE_FOLDER_ID")
    with caplog.at_level(logging.INFO), pytest.raises(main.ConfigError):
        main.run_export()
    (event,) = _events(caplog)
    assert (event.outcome, event.failure_reason, event.error_type) == (
        "failure",
        "config",
        "ConfigError",
    )


def test_an_unexpected_error_is_logged_without_its_message(wired, monkeypatch, caplog) -> None:
    class Client:
        def __init__(self, token: str) -> None:
            pass

        def fetch_export(self, days: int) -> dict[str, Any]:
            raise ConnectionError("https://api.example/?access_token=SECRET")

    monkeypatch.setattr(main, "WhoopClient", Client)
    with caplog.at_level(logging.INFO), pytest.raises(ConnectionError):
        main.run_export()
    (event,) = _events(caplog)
    assert (event.failure_reason, event.error_type) == ("unexpected", "ConnectionError")
    assert "SECRET" not in obs.JsonFormatter().format(event)


def test_the_handler_still_answers_500_and_the_event_precedes_it(
    wired, monkeypatch, caplog
) -> None:
    class Client:
        def __init__(self, token: str) -> None:
            pass

        def fetch_export(self, days: int) -> dict[str, Any]:
            raise RuntimeError("nope")

    monkeypatch.setattr(main, "WhoopClient", Client)
    with caplog.at_level(logging.INFO):
        body, status = main.trigger_upload(None)
    assert (body, status) == ("Export failed; see logs", 500)
    assert len(_events(caplog)) == 1


def test_requests_are_tagged_with_their_trace(wired, monkeypatch) -> None:
    class Request:
        def __init__(self) -> None:
            self.headers = {"X-Cloud-Trace-Context": "0123456789abcdef0123456789abcdef/5;o=1"}

    seen: list[dict[str, Any]] = []

    def capture() -> str:
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "inside", (), None)
        seen.append(json.loads(obs.JsonFormatter().format(record)))
        return "file-9"

    monkeypatch.setenv("GCP_PROJECT_ID", "proj-1")
    monkeypatch.setattr(main, "run_export", capture)
    assert main.trigger_upload(Request())[1] == 200
    assert seen[0][obs.TRACE_KEY] == "projects/proj-1/traces/0123456789abcdef0123456789abcdef"

    # The next request without the header must not inherit the previous trace.
    main.trigger_upload(None)
    assert obs.TRACE_KEY not in json.loads(
        obs.JsonFormatter().format(logging.LogRecord("x", 20, __file__, 1, "m", (), None))
    )
