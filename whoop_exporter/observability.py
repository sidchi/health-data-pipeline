"""Structured logs and run metrics for the Cloud Functions.

Cloud Logging turns a JSON line on stdout into a structured entry: ``severity``,
``message`` and ``logging.googleapis.com/trace`` are lifted out, everything else
becomes ``jsonPayload``. That is all the "metrics pipeline" needs: every run ends
by logging one ``run_finished`` event, and Terraform (``infra/terraform/observability.tf``)
turns that event into log-based metrics and alert policies. No agent, exporter or
metrics client library runs inside the function.

Three rules shape the module:

* **One summary event per run, not many counters.** ``run_finished`` carries the
  outcome, the duration, the record counts and the age of the newest record, so
  one filter answers "did it run, did it work, is the data fresh".
* **Never log the cause, only its type.** A failure event holds the exception
  *class name* and a coarse reason. Messages can carry tokens or URLs; they stay
  in the traceback of the separate ERROR entry, as before.
* **The field names are a contract.** Terraform's metric filters refer to them, so
  they are constants here and ``tests/test_terraform.py`` checks the two agree.

``health_pipeline.observability`` has the same formatter for the pipeline job. The
Cloud Function zip and the Docker image ship separately and neither contains the
other's package, so each carries its own copy; ``tests/test_pipeline_observability.py``
asserts that the two produce byte-identical lines.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# --- the contract with infra/terraform/observability.tf ---------------------------------

EVENT_FIELD = "event"
EVENT_RUN_FINISHED = "run_finished"
OUTCOME_FIELD = "outcome"
OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
JOB_FIELD = "job"
JOB_EXPORT = "whoop_export"
DATA_AGE_FIELD = "data_age_hours"
RECORDS_FIELD = "records_total"
DURATION_FIELD = "duration_seconds"
FAILURE_REASON_FIELD = "failure_reason"
REASON_CONFIG = "config"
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
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(
        JsonFormatter() if use_json else logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)


# --- run metrics ---------------------------------------------------------------------------


def _parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def newest_record_time(export: Mapping[str, Any]) -> datetime | None:
    """The latest start or end instant of any raw record in an export document.

    A cycle that is still open has ``end: null``; its start still counts.
    """
    newest: datetime | None = None
    for collection in ("cycles", "sleep", "workouts"):
        for record in export.get(collection) or ():
            for key in ("start", "end"):
                instant = _parse_instant(record.get(key))
                if instant and (newest is None or instant > newest):
                    newest = instant
    return newest


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """The one event logged when a run ends."""

    outcome: str
    duration_seconds: float
    job: str = JOB_EXPORT
    records: dict[str, int] = field(default_factory=dict)
    data_age_hours: float | None = None
    failure_reason: str | None = None
    error_type: str | None = None

    @classmethod
    def success(
        cls,
        export: Mapping[str, Any],
        *,
        duration_seconds: float,
        now: datetime,
        days_back: int,
    ) -> RunMetrics:
        records = {
            name: len(export.get(name) or ())
            for name in ("cycles", "recovery", "sleep", "workouts")
        }
        newest = newest_record_time(export)
        if newest is None:
            # Nothing came back: report the window as a lower bound, so an empty
            # fetch trips the stale-data alert instead of staying silent.
            age = float(days_back * 24)
        else:
            age = max(0.0, (now - newest).total_seconds() / 3600)
        return cls(
            OUTCOME_SUCCESS,
            duration_seconds,
            records=records,
            data_age_hours=round(age, 2),
        )

    @classmethod
    def failure(cls, exc: BaseException, *, duration_seconds: float, reason: str) -> RunMetrics:
        # Only the class name: messages can contain tokens, URLs or ids.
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
            out["records"] = dict(self.records)
            out[RECORDS_FIELD] = sum(self.records.values())
            if self.data_age_hours is not None:
                out[DATA_AGE_FIELD] = self.data_age_hours
        else:
            out[FAILURE_REASON_FIELD] = self.failure_reason
            out["error_type"] = self.error_type
        return out

    def log(self, logger: logging.Logger) -> None:
        """Emit the event: INFO on success, ERROR on failure (so severity alerts see it too)."""
        failed = self.outcome == OUTCOME_FAILURE
        text = (
            f"run failed ({self.failure_reason}: {self.error_type}) "
            f"after {self.duration_seconds:.1f}s"
            if failed
            else f"run finished in {self.duration_seconds:.1f}s: {sum(self.records.values())} "
            f"records, newest {self.data_age_hours}h old"
        )
        logger.log(logging.ERROR if failed else logging.INFO, text, extra=self.fields())
