"""``python -m health_pipeline.reconcile`` — one best daily view, and where sources disagree.

Reads exports (the same flags as ``python -m health_pipeline``) or a DuckDB
store::

    python -m health_pipeline.reconcile \\
        --whoop sample_data/whoop_sample_export.json \\
        --oura tests/fixtures/oura/oura_export.json \\
        --apple-health tests/fixtures/apple_health/export.xml

    # Prefer the ring for sleep, the watch for steps; JSON for the dashboard.
    python -m health_pipeline.reconcile --duckdb health.duckdb \\
        --priority oura,whoop,apple_health --prefer steps=apple_health \\
        --format json --output reconciled.json

Exit codes: 0 done, 1 sources disagree and ``--fail-on-disagreement`` was
given, 2 the input could not be read.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from ..connectors import ConnectorError
from ..files import atomic_write_text
from ..inputs import add_input_arguments, check_input_arguments, load_inputs
from ..schema import Source
from .core import DEFAULT_PRIORITY, ReconcileOptions, Reconciliation, reconcile, selection_units

_DEFAULT = ",".join(s.value for s in DEFAULT_PRIORITY)


def _sources(value: str) -> tuple[Source, ...]:
    try:
        return tuple(Source(part.strip()) for part in value.split(",") if part.strip())
    except ValueError as exc:
        choices = ", ".join(s.value for s in Source)
        raise argparse.ArgumentTypeError(f"{exc}; sources are {choices}") from exc


def _preference(value: str) -> tuple[str, tuple[Source, ...]]:
    name, sep, order = value.partition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(f"expected NAME=SOURCE[,SOURCE...], got {value!r}")
    return name.strip(), _sources(order)


def _parse_args(argv: Sequence[str] | None) -> tuple[argparse.Namespace, ReconcileOptions]:
    parser = argparse.ArgumentParser(
        prog="python -m health_pipeline.reconcile",
        description="Pick each daily metric from one source by priority, record which source "
        "supplied it, and flag days where the sources disagree beyond a tolerance.",
    )
    add_input_arguments(parser)
    parser.add_argument(
        "--priority", type=_sources, default=DEFAULT_PRIORITY, metavar="SRC[,SRC...]",
        help=f"global source order (default: {_DEFAULT}); unlisted sources are tried last",
    )  # fmt: skip
    parser.add_argument(
        "--prefer", type=_preference, action="append", default=[], metavar="NAME=SRC[,SRC...]",
        help="source order for one metric or group, e.g. sleep=oura (repeatable); "
        f"names: {', '.join(selection_units())}",
    )  # fmt: skip
    parser.add_argument(
        "--fail-on-disagreement", action="store_true",
        help="exit 1 if any comparable metric disagrees across sources",
    )  # fmt: skip
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("-o", "--output", type=Path, help="write the report here, not stdout")
    args = parser.parse_args(argv)
    check_input_arguments(parser, args)
    try:
        options = ReconcileOptions.with_preferences(args.priority, dict(args.prefer))
    except ValueError as exc:
        parser.error(str(exc))
    return args, options


def render(result: Reconciliation, fmt: str) -> str:
    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return result.to_markdown()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args, options = _parse_args(argv)
    try:
        dataset = load_inputs(args)
    except (ConnectorError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = reconcile(dataset, options)
    text = render(result, args.format)
    if args.output:
        atomic_write_text(args.output, text)
    else:
        sys.stdout.write(text)
    failed = args.fail_on_disagreement and bool(result.disagreements)
    logging.getLogger("health_pipeline.reconcile").log(
        logging.ERROR if failed else logging.INFO, "%s", result.summary()
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
