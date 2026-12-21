"""``python -m health_pipeline.run`` — the whole local pipeline in one idempotent command.

This is what the Docker Compose stack runs (``docker compose up``), and it works
the same way without Docker::

    python -m health_pipeline.run --data-dir .local-run/
    # .local-run/public/ now holds data/daily.json and insights/ (see README)

With no export flags it uses the committed synthetic WHOOP sample. Given
exports (the same flags as ``python -m health_pipeline``), it uses those
instead. Each run:

1. loads every input into ``<data-dir>/health.duckdb`` (incremental and
   idempotent: an identical file is skipped, a changed one is upserted);
2. reads the **whole store** back and writes the unified daily view to
   ``<data-dir>/public/data/daily.json``, the file the dashboard charts;
3. runs the data-quality checks over the store (:mod:`health_pipeline.quality`)
   and writes ``<data-dir>/public/data/quality.json``. Issues are logged, never
   fatal: the dashboard should still update when one night looks odd. Gate on
   them with ``python -m health_pipeline.quality --duckdb ...`` instead;
4. reconciles the sources into one best-available daily view with per-field
   provenance (:mod:`health_pipeline.reconcile`) and writes
   ``<data-dir>/public/data/reconciled.json``; disagreements are logged, never
   fatal;
5. runs the weekly insights job over the store and writes
   ``<data-dir>/public/insights/insights-<week>-<source>.{json,md}``.

``public/`` mirrors what a web server should expose (the same ``data/daily.json``
path the dashboard fetches); the store itself stays outside it.

The store, not the files given on this run, is the source of truth for steps 2
to 5, so loading a second export later adds to the dashboard instead of
replacing it. Every output file is replaced atomically, so the dashboard can
keep serving while the job re-runs. With the default template narrative the
outputs depend only on the stored records: running it twice changes nothing.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .connectors import ConnectorError
from .files import atomic_write_text
from .insights import InsightOptions, TemplateNarrator, weekly_summaries, write_reports
from .observability import (
    OUTCOME_SUCCESS,
    REASON_INPUT,
    REASON_UNEXPECTED,
    RunMetrics,
    configure_logging,
    data_age_hours,
)
from .quality import QualityReport, check_dataset
from .reconcile import ReconcileOptions, Reconciliation, reconcile
from .schema import HealthDataset, Source

log = logging.getLogger("health_pipeline.run")

#: The synthetic export used when no inputs are given (see ``sample_data/README.md``).
DEFAULT_SAMPLE = Path(__file__).resolve().parent.parent / "sample_data" / "whoop_sample_export.json"
DB_NAME = "health.duckdb"
#: Everything under ``public/`` is meant to be served (the Compose dashboard does);
#: the DuckDB file next to it is not.
PUBLIC_DIR = Path("public")
DAILY_PATH = PUBLIC_DIR / "data" / "daily.json"
QUALITY_PATH = PUBLIC_DIR / "data" / "quality.json"
RECONCILED_PATH = PUBLIC_DIR / "data" / "reconciled.json"
INSIGHTS_DIR = PUBLIC_DIR / "insights"

_FLAGS = {Source.WHOOP: "--whoop", Source.APPLE_HEALTH: "--apple-health", Source.OURA: "--oura"}


@dataclass(frozen=True, slots=True)
class RunResult:
    """What a run produced, for logging and tests."""

    loads: list[str]
    days: int
    sources: dict[str, tuple[str, str]]  # source -> (first day, last day)
    daily_path: Path
    quality: QualityReport
    reconciliation: Reconciliation
    reports: list[Path] = field(default_factory=list)
    metrics: RunMetrics | None = None

    def summary(self) -> str:
        spans = ", ".join(f"{s} {a}..{b}" for s, (a, b) in sorted(self.sources.items()))
        return (
            f"{self.days} days ({spans or 'no data'}) -> {self.daily_path}; "
            f"{len(self.reports) // 2} weekly insight reports; "
            f"data quality: {self.quality.summary()}; "
            f"reconciliation: {self.reconciliation.summary()}"
        )


def daily_json(dataset: HealthDataset) -> str:
    """The unified ``--daily`` view, serialised exactly like ``python -m health_pipeline``."""
    return json.dumps(dataset.daily(), indent=2, sort_keys=True) + "\n"


def quality_json(report: QualityReport) -> str:
    """The quality report as published next to ``daily.json`` (stable key order)."""
    return json.dumps(report.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def reconciled_json(result: Reconciliation) -> str:
    """The reconciliation as published next to ``daily.json`` (stable key order)."""
    return json.dumps(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def run(
    data_dir: Path,
    inputs: Sequence[tuple[Source, Path]],
    *,
    narrative: bool = True,
    force: bool = False,
    reconcile_options: ReconcileOptions | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunResult:
    """Load ``inputs`` into the store under ``data_dir`` and (re)publish every output.

    ``clock`` only feeds the run metrics (data age); no output file depends on it.
    """
    from .store import HealthStore  # duckdb is an optional dependency of the package

    started = time.monotonic()
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    with HealthStore(data_dir / DB_NAME) as store:
        results = [store.load_file(path, source, force=force) for source, path in inputs]
        loads = [str(result) for result in results]
        for line in loads:
            log.info("%s", line)
        dataset = store.read()

    daily = dataset.daily()
    daily_path = atomic_write_text(data_dir / DAILY_PATH, daily_json(dataset))
    sources: dict[str, list[str]] = {}
    for day in sorted(daily):
        for source in daily[day]:
            sources.setdefault(source, []).append(day)

    quality = check_dataset(dataset)
    atomic_write_text(data_dir / QUALITY_PATH, quality_json(quality))
    for issue in quality.issues:
        log.warning("quality %s %s: %s", issue.severity.value, issue.check, issue.message)

    reconciliation = reconcile(dataset, reconcile_options)
    atomic_write_text(data_dir / RECONCILED_PATH, reconciled_json(reconciliation))
    for d in reconciliation.disagreements:
        log.info(
            "sources disagree on %s %s: %s (used %s)",
            d.day, d.metric, ", ".join(f"{s}={v:g}" for s, v in sorted(d.values.items())), d.chosen,
        )  # fmt: skip

    summaries = weekly_summaries(dataset, InsightOptions())
    if narrative:
        narrator = TemplateNarrator()
        summaries = [s.with_narrative(narrator.narrate(s)) for s in summaries]
    reports = write_reports(summaries, data_dir / INSIGHTS_DIR)

    metrics = RunMetrics(
        OUTCOME_SUCCESS,
        time.monotonic() - started,
        records_total=len(dataset),
        records_loaded=sum(r.inserted + r.updated for r in results),
        quality_errors=len(quality.errors),
        quality_warnings=len(quality.warnings),
        data_age_hours=data_age_hours(max((r.day for r in dataset), default=None), clock()),
    )
    return RunResult(
        loads=loads,
        days=len(daily),
        sources={s: (days[0], days[-1]) for s, days in sources.items()},
        daily_path=daily_path,
        quality=quality,
        reconciliation=reconciliation,
        reports=reports,
        metrics=metrics,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m health_pipeline.run",
        description="Load exports into DuckDB, then publish the dashboard data and weekly "
        "insights. Without export flags, uses the committed synthetic WHOOP sample.",
    )
    parser.add_argument(
        "--data-dir", type=Path, required=True, metavar="DIR",
        help=f"working directory: {DB_NAME}, {DAILY_PATH} and {INSIGHTS_DIR}/ live here",
    )  # fmt: skip
    for source, flag in _FLAGS.items():
        parser.add_argument(
            flag, dest=source.value, type=Path, action="append", default=[],
            metavar="PATH", help=f"{source.value} export (repeatable)",
        )  # fmt: skip
    parser.add_argument(
        "--narrative", choices=("template", "none"), default="template",
        help="insights narrative: template (default, offline) or none",
    )  # fmt: skip
    parser.add_argument("--force", action="store_true", help="reload inputs even if already loaded")
    parser.add_argument(
        "--log-format", choices=("text", "json"), default=None,
        help="log lines as plain text or one JSON object per line for Cloud Logging "
        "(default: $LOG_FORMAT, else text)",
    )  # fmt: skip
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    # An explicit flag wins over LOG_FORMAT; wants_json() would also pick JSON on Cloud Run.
    configure_logging(json_logs=None if args.log_format is None else args.log_format == "json")
    inputs = [(s, p) for s in _FLAGS for p in getattr(args, s.value)]
    if not inputs:
        log.info("no exports given; using the synthetic sample %s", DEFAULT_SAMPLE)
        inputs = [(Source.WHOOP, DEFAULT_SAMPLE)]
    started = time.monotonic()
    try:
        result = run(
            args.data_dir, inputs, narrative=args.narrative == "template", force=args.force
        )
    except (ConnectorError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        RunMetrics.failure(
            exc, duration_seconds=time.monotonic() - started, reason=REASON_INPUT
        ).log(log)
        return 2
    except Exception as exc:
        RunMetrics.failure(
            exc, duration_seconds=time.monotonic() - started, reason=REASON_UNEXPECTED
        ).log(log)
        raise
    log.info("ready: %s", result.summary())
    if result.metrics is not None:
        result.metrics.log(log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
