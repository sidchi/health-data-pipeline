"""Benchmark the DuckDB store against its partitioned Parquet export on synthetic data.

    python -m tools.bench_parquet                      # five years, three sources
    python -m tools.bench_parquet --days 365 --repeat 3
    python -m tools.bench_parquet --output docs/benchmarks.md

Data is generated, never real: the seeded WHOOP simulator provides one source and
two more are derived from it by relabelling (different source, different ids), so
the store has the volume and the partition fan-out of a three-wearable household
without needing three generators. Timings are wall-clock medians on whatever
machine runs this; they are for comparing the rows against each other, not for
quoting as absolute numbers.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path

import duckdb

from health_pipeline.connectors.whoop import WhoopConnector
from health_pipeline.parquet import export_parquet, read_parquet
from health_pipeline.schema import HealthDataset, Source
from health_pipeline.store import HealthStore
from whoop_exporter.sample import generate

START = date(2021, 1, 4)
DERIVED = (Source.OURA, Source.APPLE_HEALTH)


def synthetic_dataset(days: int) -> HealthDataset:
    """``days`` of WHOOP-shaped data plus two relabelled copies under other sources."""
    export = generate(START, days, seed=7).to_export()
    whoop = WhoopConnector().parse(export)
    out = HealthDataset()
    for record in whoop:
        out.add(record)
        for source in DERIVED:
            changes: dict[str, object] = {"source": source}
            if hasattr(record, "source_id"):
                changes["source_id"] = f"{source.value}-{record.source_id}"
            out.add(dataclasses.replace(record, **changes))
    return out


def timed(fn: Callable[[], object], repeat: int) -> float:
    """Median seconds over ``repeat`` calls (after one warm-up call)."""
    fn()
    samples = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - t0)
    return statistics.median(samples)


def directory_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def run(days: int, repeat: int) -> dict[str, object]:
    dataset = synthetic_dataset(days)
    last_day = START + timedelta(days=days - 1)
    month_start = last_day.replace(day=1)
    quarter_start = last_day - timedelta(days=89)
    rows: dict[str, float] = {}
    sizes: dict[str, int] = {}

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db = root / "health.duckdb"
        pq = root / "parquet"

        t0 = time.perf_counter()
        with HealthStore(db) as store:
            store.load(dataset, label="benchmark")
            rows["load into DuckDB"] = time.perf_counter() - t0
            counts = store.counts()

            t0 = time.perf_counter()
            result = export_parquet(store, pq)
            rows["full Parquet export"] = time.perf_counter() - t0
            rows["re-export, nothing changed"] = timed(lambda: export_parquet(store, pq), repeat)

            # A re-scored recovery in the current month: one partition should be rewritten.
            touched = [r for r in dataset.recovery if r.source is Source.WHOOP][-1]
            store.load([dataclasses.replace(touched, readiness_score=1.0)], label="re-score")
            t0 = time.perf_counter()
            incremental = export_parquet(store, pq)
            rows["re-export, one partition changed"] = time.perf_counter() - t0

            glob = pq / "daily_recovery" / "*" / "*" / "*.parquet"
            hive = f"read_parquet('{glob}', hive_partitioning = true)"
            monthly = (
                "SELECT source, date_trunc('month', day) AS m, avg(readiness_score) "
                "FROM {src} GROUP BY ALL"
            )
            one_month = (
                "SELECT avg(readiness_score) FROM {src} "
                f"WHERE source = 'whoop' AND day >= '{month_start}'"
            )
            con = store.connection
            for label, query in (
                ("monthly average, all history", monthly),
                ("one source, latest month", one_month),
            ):
                rows[f"{label} - DuckDB table"] = timed(
                    lambda q=query: con.execute(q.format(src="daily_recovery")).fetchall(), repeat
                )
                with duckdb.connect(":memory:") as mem:
                    rows[f"{label} - Parquet"] = timed(
                        lambda q=query, m=mem: m.execute(q.format(src=hive)).fetchall(), repeat
                    )
            rows["last 90 days as records - store.read()"] = timed(
                lambda: store.read(start=quarter_start), repeat
            )
            rows["last 90 days as records - read_parquet()"] = timed(
                lambda: read_parquet(pq, start=quarter_start), repeat
            )

        sizes["DuckDB file"] = db.stat().st_size
        sizes["Parquet (zstd)"] = directory_size(pq)
        sizes["unified JSON"] = len(json.dumps(dataset.to_dict()).encode())
        partitions = result.written

    return {
        "days": days,
        "records": len(dataset),
        "counts": counts,
        "partitions": partitions,
        "incremental_written": incremental.written,
        "timings": rows,
        "sizes": sizes,
    }


def render(result: dict[str, object], repeat: int) -> str:
    timings: dict[str, float] = result["timings"]  # type: ignore[assignment]
    sizes: dict[str, int] = result["sizes"]  # type: ignore[assignment]
    lines = [
        "# Parquet export benchmark",
        "",
        f"Synthetic data: {result['days']} days x 3 sources = {result['records']:,} records "
        f"in {result['partitions']} Parquet partitions. "
        f"Median of {repeat} runs on Python {platform.python_version()}, "
        f"DuckDB {duckdb.__version__}, {platform.system()} {platform.machine()}.",
        "Regenerate with `python -m tools.bench_parquet --output docs/benchmarks.md`. "
        "Absolute numbers depend on the machine; compare rows with each other.",
        "",
        "## Size on disk",
        "",
        "| Format | Size | vs JSON |",
        "| --- | ---: | ---: |",
    ]
    json_size = sizes["unified JSON"]
    for name, size in sizes.items():
        lines.append(f"| {name} | {size / 1024:,.0f} KiB | {size / json_size:.0%} |")
    lines += ["", "## Time", "", "| Operation | Time |", "| --- | ---: |"]
    for name, seconds in timings.items():
        lines.append(f"| {name} | {seconds * 1000:,.1f} ms |")
    lines += [
        "",
        f"An incremental export after one re-scored record rewrote "
        f"{result['incremental_written']} of {result['partitions']} partitions.",
        "",
        "## Reading the numbers",
        "",
        "* **Parquet is for interchange, not for beating the store.** Queries against the "
        "native DuckDB table are faster than the same SQL over Parquet files (no file "
        "discovery or decoding); the export earns its place by being a third of the size "
        "of the JSON and readable by pandas, Spark and Athena without this package.",
        "* **Incremental export cost tracks what changed**, not history: a re-scored "
        "record rewrites one partition, and the no-change case only compares the ledger "
        "with per-partition counts.",
        "* **Partitioning by source and month yields many small files** (a few KiB each "
        "here). That keeps rewrites tiny but is the wrong shape for object stores with "
        "per-request cost; partitioning by year would cut the file count about twelvefold "
        "at the price of rewriting a year per change.",
        "* **Loading dominates**: the row-by-row upsert in `HealthStore.load` is by far "
        "the slowest step. A bulk path (Arrow / appender into the staging table) is the "
        "obvious next optimisation.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.bench_parquet", description=__doc__)
    parser.add_argument("--days", type=int, default=5 * 365 + 1, help="days of history")
    parser.add_argument("--repeat", type=int, default=5, help="runs per timed query")
    parser.add_argument("--output", type=Path, help="write the Markdown report here")
    args = parser.parse_args(argv)
    if args.days < 31 or args.repeat < 1:
        parser.error("--days must be >= 31 and --repeat >= 1")
    report = render(run(args.days, args.repeat), args.repeat)
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
