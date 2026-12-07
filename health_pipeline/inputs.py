"""Command-line input handling shared by the report CLIs (``quality``, ``reconcile``).

Both read the same two kinds of input: export files given with the per-source
flags of ``python -m health_pipeline``, or an existing DuckDB store. Keeping the
flags and the loading rule in one place means the CLIs cannot drift apart.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from .connectors import get_connector
from .schema import HealthDataset, Source

#: The export flag for each source, in the order they are listed in ``--help``.
INPUT_FLAGS: dict[Source, str] = {
    Source.WHOOP: "--whoop",
    Source.APPLE_HEALTH: "--apple-health",
    Source.OURA: "--oura",
}


def add_input_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the repeatable per-source export flags and ``--duckdb``."""
    for source, flag in INPUT_FLAGS.items():
        parser.add_argument(
            flag, dest=source.value, type=Path, action="append", default=[],
            metavar="PATH", help=f"{source.value} export (repeatable)",
        )  # fmt: skip
    parser.add_argument("--duckdb", type=Path, metavar="DB", help="read from this DuckDB store")


def check_input_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exactly one kind of input: exports, or a store (``parser.error`` otherwise)."""
    has_exports = any(getattr(args, s.value) for s in INPUT_FLAGS)
    if has_exports == bool(args.duckdb):
        parser.error("give either --duckdb or at least one of " + ", ".join(INPUT_FLAGS.values()))


def load_inputs(args: argparse.Namespace) -> HealthDataset:
    """Read the store, or parse and merge every export.

    Raises :class:`FileNotFoundError` for a missing store (opening one would
    silently create an empty database) and lets :class:`ConnectorError` and
    :class:`OSError` from the connectors propagate for the CLI to report.
    """
    if args.duckdb:
        if not args.duckdb.is_file():
            raise FileNotFoundError(f"no DuckDB store at {args.duckdb}")
        from .store import HealthStore  # duckdb is optional

        with HealthStore(args.duckdb) as store:
            return store.read()
    return HealthDataset.merge(
        *(get_connector(s).load(path) for s in INPUT_FLAGS for path in getattr(args, s.value))
    )
