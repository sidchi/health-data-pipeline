"""``python -m health_pipeline.quality`` — check exports or a store, optionally as a gate.

Reads exports (the same flags as ``python -m health_pipeline``) or a DuckDB
store and prints a report::

    python -m health_pipeline.quality --whoop sample_data/whoop_sample_export.json

    # In a scheduled job: fail (exit 1) if the store has errors or WHOOP went quiet.
    python -m health_pipeline.quality --duckdb health.duckdb --as-of today \\
        --max-staleness-days 2 --format json --output quality.json

Exit codes: 0 the gate passed, 1 it failed (see ``--fail-on``), 2 the input
could not be read.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from ..connectors import ConnectorError, get_connector
from ..files import atomic_write_text
from ..schema import HealthDataset, Source
from .checks import DEFAULT_MAX_STALENESS_DAYS, FailOn, QualityOptions, QualityReport, check_dataset

_FLAGS = {Source.WHOOP: "--whoop", Source.APPLE_HEALTH: "--apple-health", Source.OURA: "--oura"}


def _as_of(value: str) -> date:
    if value == "today":
        # The caller's local calendar day is what "today" means here.
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD or 'today', got {value!r}") from exc


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m health_pipeline.quality",
        description="Data-quality checks: implausible values, overlapping sleeps, sleep-stage "
        "totals, coverage gaps and (with --as-of) stale or future-dated data.",
    )
    for source, flag in _FLAGS.items():
        parser.add_argument(
            flag, dest=source.value, type=Path, action="append", default=[],
            metavar="PATH", help=f"{source.value} export (repeatable)",
        )  # fmt: skip
    parser.add_argument("--duckdb", type=Path, metavar="DB", help="read from this DuckDB store")
    parser.add_argument(
        "--as-of", type=_as_of, metavar="DAY",
        help="check freshness against this day (YYYY-MM-DD or 'today'); off by default",
    )  # fmt: skip
    parser.add_argument(
        "--max-staleness-days", type=int, default=DEFAULT_MAX_STALENESS_DAYS,
        metavar="N", help="with --as-of: a source with no data for more than N days is an error",
    )  # fmt: skip
    parser.add_argument(
        "--fail-on", choices=[f.value for f in FailOn], default=FailOn.ERROR.value,
        help="exit 1 on errors (default), on any issue (warning), or never",
    )  # fmt: skip
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("-o", "--output", type=Path, help="write the report here, not stdout")
    args = parser.parse_args(argv)
    has_exports = any(getattr(args, s.value) for s in _FLAGS)
    if has_exports == bool(args.duckdb):
        parser.error("give either --duckdb or at least one of " + ", ".join(_FLAGS.values()))
    if args.max_staleness_days < 0:
        parser.error("--max-staleness-days must be >= 0")
    return args


def _load(args: argparse.Namespace) -> HealthDataset:
    if args.duckdb:
        if not args.duckdb.is_file():
            # HealthStore would silently create an empty database.
            raise FileNotFoundError(f"no DuckDB store at {args.duckdb}")
        from ..store import HealthStore  # duckdb is optional

        with HealthStore(args.duckdb) as store:
            return store.read()
    return HealthDataset.merge(
        *(get_connector(s).load(path) for s in _FLAGS for path in getattr(args, s.value))
    )


def render(report: QualityReport, fmt: str) -> str:
    if fmt == "json":
        return json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n"
    return report.to_markdown()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)
    try:
        dataset = _load(args)
    except (ConnectorError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    options = QualityOptions(as_of=args.as_of, max_staleness_days=args.max_staleness_days)
    report = check_dataset(dataset, options)
    text = render(report, args.format)
    if args.output:
        atomic_write_text(args.output, text)
    else:
        sys.stdout.write(text)
    failed = report.fails(args.fail_on)
    logging.getLogger("health_pipeline.quality").log(
        logging.ERROR if failed else logging.INFO,
        "%s: %s (fail-on %s)", "FAILED" if failed else "passed", report.summary(), args.fail_on,
    )  # fmt: skip
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
