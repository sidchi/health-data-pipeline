"""Run metrics and JSON logs of ``python -m health_pipeline.run``."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from health_pipeline import observability as pobs
from health_pipeline.run import DAILY_PATH, main, run
from health_pipeline.schema import Source
from whoop_exporter import observability as fobs

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = REPO_ROOT / "sample_data" / "whoop_sample_export.json"


@pytest.fixture(autouse=True)
def restore_root_logging():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


# --- the two formatters must not drift -------------------------------------------------------


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord("health.test", logging.WARNING, __file__, 1, "msg %s", ("x",), None)
    record.created = 1_767_225_600.123  # 2026-01-01T00:00:00.123Z
    record.__dict__.update(extra)
    return record


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"event": "run_finished", "job": "x", "records_total": 3, "age": 1.5, "nested": {"a": [1]}},
        {"severity": "CRITICAL", "when": date(2026, 1, 1), "text": "naïve ✓"},
    ],
)
def test_both_formatters_emit_identical_lines(extra: dict[str, object]) -> None:
    assert pobs.JsonFormatter().format(_record(**extra)) == fobs.JsonFormatter().format(
        _record(**extra)
    )


def test_both_modules_share_the_event_contract() -> None:
    for name in (
        "EVENT_FIELD",
        "EVENT_RUN_FINISHED",
        "OUTCOME_FIELD",
        "OUTCOME_SUCCESS",
        "OUTCOME_FAILURE",
        "JOB_FIELD",
        "DATA_AGE_FIELD",
        "RECORDS_FIELD",
        "DURATION_FIELD",
        "FAILURE_REASON_FIELD",
        "TRACE_KEY",
        "SEVERITY",
    ):
        assert getattr(pobs, name) == getattr(fobs, name), name
    assert pobs.JOB_PIPELINE != fobs.JOB_EXPORT


@pytest.mark.parametrize(
    "env", [{}, {"K_SERVICE": "s"}, {"CLOUD_RUN_JOB": "j"}, {"LOG_FORMAT": "json"}]
)
def test_both_modules_choose_json_alike(env: dict[str, str]) -> None:
    assert pobs.wants_json(env) == fobs.wants_json(env)


# --- data age ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("newest", "now", "hours"),
    [
        (date(2026, 1, 10), datetime(2026, 1, 11, 0, 0, tzinfo=UTC), 0.0),  # day just ended
        (date(2026, 1, 10), datetime(2026, 1, 10, 15, 0, tzinfo=UTC), 0.0),  # today: not negative
        (date(2026, 1, 10), datetime(2026, 1, 12, 6, 0, tzinfo=UTC), 30.0),
        (date(2026, 1, 1), datetime(2026, 1, 8, 0, 0, tzinfo=UTC), 144.0),
    ],
)
def test_data_age_counts_from_the_end_of_the_newest_day(
    newest: date, now: datetime, hours: float
) -> None:
    assert pobs.data_age_hours(newest, now) == hours


def test_an_empty_store_has_no_age() -> None:
    assert pobs.data_age_hours(None, datetime(2026, 1, 1, tzinfo=UTC)) is None


# --- metrics from a real run ---------------------------------------------------------------------


def test_run_metrics_describe_the_store_and_the_load(tmp_path: Path) -> None:
    sample_end = date(2026, 2, 1)
    clock = lambda: datetime.combine(sample_end + timedelta(days=30), datetime.min.time(), UTC)  # noqa: E731

    first = run(tmp_path, [(Source.WHOOP, SAMPLE)], clock=clock)
    assert first.metrics is not None
    assert first.metrics.outcome == "success"
    assert first.metrics.records_total > 0
    assert first.metrics.records_loaded == first.metrics.records_total  # an empty store
    assert first.metrics.quality_errors == 0
    assert first.metrics.quality_warnings == len(first.quality.warnings)
    assert first.metrics.data_age_hours is not None and first.metrics.data_age_hours > 24
    assert first.metrics.duration_seconds >= 0

    again = run(tmp_path, [(Source.WHOOP, SAMPLE)], clock=clock)
    assert again.metrics is not None
    assert again.metrics.records_loaded == 0  # identical file: skipped
    assert again.metrics.records_total == first.metrics.records_total


def test_the_clock_feeds_the_metrics_only_never_the_published_files(tmp_path: Path) -> None:
    one, two = tmp_path / "a", tmp_path / "b"
    run(one, [(Source.WHOOP, SAMPLE)], clock=lambda: datetime(2026, 3, 1, tzinfo=UTC))
    result = run(two, [(Source.WHOOP, SAMPLE)], clock=lambda: datetime(2027, 3, 1, tzinfo=UTC))
    assert (one / DAILY_PATH).read_bytes() == (two / DAILY_PATH).read_bytes()
    assert result.metrics is not None and result.metrics.data_age_hours > 8000


def test_quality_problems_are_counted_in_the_metrics(tmp_path: Path) -> None:
    """The same night imported twice under a new id is a double-counted, error-level overlap."""
    export = json.loads(SAMPLE.read_text(encoding="utf-8"))
    export["sleep"].append({**export["sleep"][0], "id": "duplicate-night", "v1_id": 1})
    doubled = tmp_path / "doubled.json"
    doubled.write_text(json.dumps(export), encoding="utf-8")

    result = run(tmp_path / "out", [(Source.WHOOP, doubled)])
    assert result.metrics is not None
    assert result.metrics.quality_errors == len(result.quality.errors) > 0
    assert result.metrics.fields()["quality_errors"] == result.metrics.quality_errors


def test_event_fields_for_success_and_failure() -> None:
    ok = pobs.RunMetrics(
        "success",
        1.23456,
        records_total=10,
        records_loaded=4,
        quality_errors=1,
        quality_warnings=2,
        data_age_hours=3.5,
    )
    assert ok.fields() == {
        "event": "run_finished",
        "job": "health_pipeline",
        "outcome": "success",
        "duration_seconds": 1.235,
        "records_total": 10,
        "records_loaded": 4,
        "quality_errors": 1,
        "quality_warnings": 2,
        "data_age_hours": 3.5,
    }
    empty = pobs.RunMetrics("success", 0.1)
    assert "data_age_hours" not in empty.fields()

    failed = pobs.RunMetrics.failure(
        OSError("/home/me/secret.json"), duration_seconds=0.5, reason="input"
    )
    assert failed.fields() == {
        "event": "run_finished",
        "job": "health_pipeline",
        "outcome": "failure",
        "duration_seconds": 0.5,
        "failure_reason": "input",
        "error_type": "OSError",
    }


# --- the command line ----------------------------------------------------------------------------


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_json_log_format_emits_parseable_lines_and_one_run_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--data-dir", str(tmp_path), "--log-format", "json"]) == 0
    entries = _json_lines(capsys.readouterr().err)
    assert entries, "expected log lines on stderr"
    assert all({"severity", "message", "time", "logger"} <= set(e) for e in entries)
    (event,) = [e for e in entries if e.get("event") == "run_finished"]
    assert event["job"] == "health_pipeline"
    assert event["outcome"] == "success"
    assert event["severity"] == "INFO"
    assert event["records_total"] > 0


def test_the_environment_selects_json_and_the_flag_overrides_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")
    assert main(["--data-dir", str(tmp_path / "env")]) == 0
    assert _json_lines(capsys.readouterr().err)

    assert main(["--data-dir", str(tmp_path / "flag"), "--log-format", "text"]) == 0
    err = capsys.readouterr().err
    assert "INFO health_pipeline.run: ready:" in err
    with pytest.raises(json.JSONDecodeError):
        _json_lines(err)


def test_text_is_the_default_locally(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("LOG_FORMAT", "K_SERVICE", "CLOUD_RUN_JOB"):
        monkeypatch.delenv(key, raising=False)
    assert main(["--data-dir", str(tmp_path)]) == 0
    assert "INFO health_pipeline.run: run finished in" in capsys.readouterr().err


def test_a_bad_input_logs_a_failure_event_and_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing" / "secret-name.json"
    code = main(
        ["--data-dir", str(tmp_path / "out"), "--whoop", str(missing), "--log-format", "json"]
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err or "error:" in captured.out
    (event,) = [e for e in _json_lines_lenient(captured.err) if e.get("event") == "run_finished"]
    assert event["outcome"] == "failure"
    assert event["severity"] == "ERROR"
    assert event["failure_reason"] == "input"
    assert "secret-name" not in json.dumps(event)


def _json_lines_lenient(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # the plain "error: ..." line for the operator
    return out
