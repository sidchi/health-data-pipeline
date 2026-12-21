"""Structured logs and a run summary for ``python -m health_pipeline.run``.

Pass ``--log-format json`` (or set ``LOG_FORMAT=json``) and every log line becomes one
JSON object in the shape Cloud Logging parses, so the job can run as a Cloud Run job
or on any host that ships container stdout to a log pipeline. Every run ends with one
``run_finished`` event (``job="health_pipeline"``) carrying what an operator asks
first: did it work, how many records were loaded, how many data-quality errors and
warnings there were, and how old the newest data is.

The Cloud Function (``whoop_exporter.observability``) logs the same event name and
field names with ``job="whoop_export"``. The Function zip and the Docker image ship
separately and neither contains the other's package, so each carries its own copy of
the formatter; ``tests/test_pipeline_observability.py`` asserts they emit identical lines.
Terraform builds the pipeline's log-based metrics only when ``pipeline_job_logs`` is set,
because a Compose or laptop run never reaches Cloud Logging.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

# --- the contract with infra/terraform/observability.tf ---------------------------------

EVENT_FIELD = "event"
EVENT_RUN_FINISHED = "run_finished"
OUTCOME_FIELD = "outcome"
OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
JOB_FIELD = "job"
JOB_PIPELINE = "health_pipeline"
DATA_AGE_FIELD = "data_age_hours"
RECORDS_FIELD = "records_total"
DURATION_FIELD = "duration_seconds"
FAILURE_REASON_FIELD = "failure_reason"
REASON_INPUT = "input"
REASON_UNEXPECTED = "unexpected"

#: Cloud Logging severity names, which differ from Python's for WARNING.
SEVERITY = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}
TRACE_KEY = "logging.googleapis.com/trace"

_STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}
#: Keys the formatter owns; ``extra={"severity": ...}`` cannot overwrite them.
_RESERVED = frozenset({"severity", "message", "time", "logger", TRACE_KEY})

_trace: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace", default=None)


def set_trace_context(header: str | None, project_id: str | None) -> None:
    """Correlate this request's log lines with its Cloud Trace span.

    ``header`` is the ``X-Cloud-Trace-Context`` value (``TRACE_ID/SPAN_ID;o=1``).
    Anything that does not look like a trace id clears the context instead.
    """
    trace_id = (header or "").split("/", 1)[0].strip().lower()
    valid = len(trace_id) == 32 and all(c in "0123456789abcdef" for c in trace_id)
    _trace.set(f"projects/{project_id}/traces/{trace_id}" if valid and project_id else None)


class JsonFormatter(logging.Formatter):
    """One JSON object per line, in the shape Cloud Logging parses.

    Extra fields passed as ``logger.info("...", extra={"records_total": 3})`` are
    merged at the top level. A traceback is appended to ``message``, which is what
    Error Reporting groups on. Values that are not JSON-serialisable are stringified
    rather than losing the line.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        elif record.exc_text:
            message = f"{message}\n{record.exc_text}"
        payload: dict[str, Any] = {
            "severity": SEVERITY.get(record.levelno, "DEFAULT"),
            "message": message,
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "logger": record.name,
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and key not in _RESERVED:
                payload[key] = value
        if trace := _trace.get():
            payload[TRACE_KEY] = trace
        return json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))


def wants_json(env: Mapping[str, str] | None = None) -> bool:
    """``LOG_FORMAT`` wins; otherwise JSON exactly when running on Cloud Run (service or job)."""
    env = os.environ if env is None else env
    choice = env.get("LOG_FORMAT", "").strip().lower()
    if choice:
        return choice == "json"
    return bool(env.get("K_SERVICE") or env.get("CLOUD_RUN_JOB"))


def configure_logging(
    level: int = logging.INFO, *, json_logs: bool | None = None, stream: Any = None
) -> None:
    """Install one root handler (replacing any other, e.g. the functions-framework's).

    Idempotent: calling it twice does not duplicate lines.
    """
    use_json = wants_json() if json_logs is None else json_logs
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(
        JsonFormatter() if use_json else logging.Formatter("%(levelname)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)


# --- run metrics ---------------------------------------------------------------------------

QUALITY_ERRORS_FIELD = "quality_errors"
QUALITY_WARNINGS_FIELD = "quality_warnings"
RECORDS_LOADED_FIELD = "records_loaded"


def data_age_hours(newest_day: date | None, now: datetime) -> float | None:
    """Hours since the end (UTC midnight) of the newest day with data; 0 if it is today.

    ``None`` when the store is empty: there is no age to report, and the failure to
    produce data shows up in ``records_total`` instead.
    """
    if newest_day is None:
        return None
    end_of_day = datetime.combine(newest_day + timedelta(days=1), datetime.min.time(), UTC)
    return round(max(0.0, (now - end_of_day).total_seconds() / 3600), 2)


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """The one event logged when a pipeline run ends."""

    outcome: str
    duration_seconds: float
    job: str = JOB_PIPELINE
    records_total: int = 0
    records_loaded: int = 0
    quality_errors: int = 0
    quality_warnings: int = 0
    data_age_hours: float | None = None
    failure_reason: str | None = None
    error_type: str | None = None

    @classmethod
    def failure(cls, exc: BaseException, *, duration_seconds: float, reason: str) -> RunMetrics:
        # Only the class name: messages can contain file paths from the operator's disk.
        return cls(
            OUTCOME_FAILURE,
            duration_seconds,
            failure_reason=reason,
            error_type=type(exc).__name__,
        )

    def fields(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            EVENT_FIELD: EVENT_RUN_FINISHED,
            JOB_FIELD: self.job,
            OUTCOME_FIELD: self.outcome,
            DURATION_FIELD: round(self.duration_seconds, 3),
        }
        if self.outcome == OUTCOME_SUCCESS:
            out[RECORDS_FIELD] = self.records_total
            out[RECORDS_LOADED_FIELD] = self.records_loaded
            out[QUALITY_ERRORS_FIELD] = self.quality_errors
            out[QUALITY_WARNINGS_FIELD] = self.quality_warnings
            if self.data_age_hours is not None:
                out[DATA_AGE_FIELD] = self.data_age_hours
        else:
            out[FAILURE_REASON_FIELD] = self.failure_reason
            out["error_type"] = self.error_type
        return out

    def log(self, logger: logging.Logger) -> None:
        """Emit the event: INFO on success, ERROR on failure."""
        failed = self.outcome == OUTCOME_FAILURE
        text = (
            f"run failed ({self.failure_reason}: {self.error_type}) "
            f"after {self.duration_seconds:.1f}s"
            if failed
            else f"run finished in {self.duration_seconds:.1f}s: {self.records_total} records "
            f"({self.records_loaded} loaded), {self.quality_errors} quality errors, "
            f"{self.quality_warnings} warnings, newest data {self.data_age_hours}h old"
        )
        logger.log(logging.ERROR if failed else logging.INFO, text, extra=self.fields())
