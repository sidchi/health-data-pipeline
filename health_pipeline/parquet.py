"""Partitioned Parquet export of the DuckDB store, incremental and crash-safe.

Parquet is the interchange format for everything that is not this package:
pandas, Spark, Athena, BigQuery external tables and DuckDB itself all read a
Hive-partitioned directory without any code from here::

    <destination>/
        _manifest.json
        sleep_sessions/source=whoop/month=2026-01/part-0.parquet
        sleep_sessions/source=oura/month=2026-01/part-0.parquet
        daily_recovery/source=whoop/month=2026-01/part-0.parquet
        ...

**Partitioning.** ``source`` and ``month``, where the month is that of the
record's attributed local ``day`` (see ``docs/time.md``), not of the UTC
instant, so a night's sleep and its recovery always land in the same month. The
two keys match how the data is queried: one wearer's metrics for a date range.
A year of daily data per source is a few hundred rows, so a partition is a
single small file. Partition columns live in the path only, as is
conventional, so ``read_parquet(..., hive_partitioning=true)`` restores them.

**Incremental.** The store's ``export_partitions`` ledger records, for each
partition written, how many rows it held and the highest load run it reflected.
An export rewrites a partition only if its rows changed since (a new row, or a
row WHOOP re-scored), if it is missing on disk, or if ``full=True``; WHOOP's
rolling windows mean that is nearly always just the current month.

**Crash safety.** Each file is written to a temporary name and renamed into
place, and the ledger row is committed only after the rename. A crash can
therefore leave an unrecorded (stale or fresh) file, which the next run
rewrites, but never a ledger entry that promises a file that is not there.
``_manifest.json`` is replaced atomically last.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import duckdb

from .schema import SUPPORTED_SCHEMA_VERSIONS, HealthDataset, SchemaError, Source
from .store import SCHEMA_VERSION as STORE_SCHEMA_VERSION
from .store import TABLES, HealthStore, _from_row, _now

MANIFEST = "_manifest.json"
PART_NAME = "part-0.parquet"
COMPRESSIONS = ("zstd", "snappy", "gzip", "uncompressed")
_MONTH = re.compile(r"^\d{4}-\d{2}$")
_HIVE_TYPES = "{'source': 'VARCHAR', 'month': 'VARCHAR'}"


@dataclass(frozen=True, slots=True)
class ExportResult:
    """What one export did, in partitions (one file each) and rows."""

    destination: Path
    written: int
    skipped: int
    rows_written: int

    def __str__(self) -> str:
        return (
            f"{self.destination}: wrote {self.written} partitions "
            f"({self.rows_written} rows), {self.skipped} unchanged"
        )


def _sql_path(path: Path | str) -> str:
    return str(path).replace("'", "''")


def partition_dir(destination: Path, table: str, source: str, month: date) -> Path:
    """Where the partition for ``(table, source, month)`` lives."""
    return destination / table / f"source={source}" / f"month={month:%Y-%m}"


def export_parquet(
    store: HealthStore,
    destination: str | Path,
    *,
    full: bool = False,
    compression: str = "zstd",
) -> ExportResult:
    """Write every table to ``destination`` as ``source=/month=`` partitioned Parquet.

    Only partitions that changed since the last export to this destination are
    rewritten, unless ``full`` is set. Safe to run repeatedly and to interrupt.
    """
    if compression not in COMPRESSIONS:
        raise ValueError(f"compression must be one of {COMPRESSIONS}, got {compression!r}")
    root = Path(destination).resolve()
    key = str(root)
    con = store.connection
    written = skipped = rows_written = 0

    for table in TABLES:
        current = con.execute(
            f"SELECT source, date_trunc('month', day)::DATE AS month, count(*), "
            f"max(last_changed_run_id) FROM {table.name} GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall()
        recorded = {
            (src, month): (rows, run)
            for src, month, rows, run in con.execute(
                "SELECT source, month, row_count, through_run_id FROM export_partitions "
                "WHERE destination = ? AND table_name = ?",
                [key, table.name],
            ).fetchall()
        }
        columns = ", ".join(c for c in table.data_columns if c != "source")
        order = "day, start_utc, source_id" if table.derived_day else "day"

        for source, month, rows, run_id in current:
            target = partition_dir(root, table.name, source, month) / PART_NAME
            if not full and recorded.get((source, month)) == (rows, run_id) and target.exists():
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.tmp")
            con.execute(
                f"COPY (SELECT {columns} FROM {table.name} "
                f"WHERE source = ? AND date_trunc('month', day)::DATE = ? ORDER BY {order}) "
                f"TO '{_sql_path(tmp)}' (FORMAT PARQUET, COMPRESSION {compression})",
                [source, month],
            )
            os.replace(tmp, target)
            con.execute(
                "INSERT OR REPLACE INTO export_partitions VALUES (?, ?, ?, ?, ?, ?, ?)",
                [key, table.name, source, month, rows, run_id, _now()],
            )
            written += 1
            rows_written += rows

    _write_manifest(store, root)
    return ExportResult(root, written, skipped, rows_written)


def _write_manifest(store: HealthStore, root: Path) -> None:
    rows = store.connection.execute(
        "SELECT table_name, source, month, row_count FROM export_partitions "
        "WHERE destination = ? ORDER BY 1, 2, 3",
        [str(root)],
    ).fetchall()
    manifest: dict[str, Any] = {
        "schema_version": STORE_SCHEMA_VERSION,
        "unified_schema_version": max(SUPPORTED_SCHEMA_VERSIONS),
        "partitioned_by": ["source", "month"],
        "tables": {},
    }
    for table_name, source, month, count in rows:
        manifest["tables"].setdefault(table_name, []).append(
            {
                "source": source,
                "month": f"{month:%Y-%m}",
                "rows": count,
                "path": f"{table_name}/source={source}/month={month:%Y-%m}/{PART_NAME}",
            }
        )
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".{MANIFEST}.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, root / MANIFEST)


def read_manifest(destination: str | Path) -> dict[str, Any]:
    """The export's manifest; raises :class:`SchemaError` if it is missing or too new."""
    path = Path(destination) / MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SchemaError(f"{destination} has no {MANIFEST}; not a Parquet export") from exc
    if manifest.get("schema_version", 0) > STORE_SCHEMA_VERSION:
        raise SchemaError(
            f"{destination} was written by schema v{manifest['schema_version']}, "
            f"newer than this code (v{STORE_SCHEMA_VERSION})"
        )
    return manifest


def read_parquet(
    destination: str | Path,
    *,
    sources: Sequence[Source | str] | None = None,
    start: date | None = None,
    end: date | None = None,
) -> HealthDataset:
    """Records with ``day`` in ``[start, end]`` read back from an export.

    Filters on ``source`` and ``month`` are applied to the directory names, so
    DuckDB opens only the partitions that can contain matching rows.
    """
    root = Path(destination)
    read_manifest(root)
    where: list[str] = []
    params: list[Any] = []
    if sources is not None:
        where.append(f"source IN ({', '.join('?' * len(sources))})")
        params += [Source(s).value for s in sources]
    if start is not None:
        where.append("month >= ?")
        params.append(f"{start:%Y-%m}")
        where.append("day >= ?")
        params.append(start)
    if end is not None:
        where.append("month <= ?")
        params.append(f"{end:%Y-%m}")
        where.append("day <= ?")
        params.append(end)
    clause = f" WHERE {' AND '.join(where)}" if where else ""

    dataset = HealthDataset()
    with duckdb.connect(":memory:") as con:
        for table in TABLES:
            if not (root / table.name).is_dir():
                continue
            glob = _sql_path(root / table.name / "*" / "*" / "*.parquet")
            cols = table.data_columns
            cursor = con.execute(
                f"SELECT {', '.join(cols)} FROM read_parquet('{glob}', "
                f"hive_partitioning = true, hive_types = {_HIVE_TYPES}){clause} "
                f"ORDER BY {', '.join(table.key)}",
                params,
            )
            for values in cursor.fetchall():
                dataset.add(_from_row(table, dict(zip(cols, values, strict=True))))
    return dataset
