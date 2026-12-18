# Parquet export benchmark

Synthetic data: 1826 days x 3 sources = 21,480 records in 732 Parquet partitions. Median of 5 runs on Python 3.13.18, DuckDB 2.0.1, Linux x86_64.
Regenerate with `python -m tools.bench_parquet --output docs/benchmarks.md`. Absolute numbers depend on the machine; compare rows with each other.

## Size on disk

| Format | Size | vs JSON |
| --- | ---: | ---: |
| DuckDB file | 5,644 KiB | 96% |
| Parquet (zstd) | 2,236 KiB | 38% |
| unified JSON | 5,852 KiB | 100% |

## Time

| Operation | Time |
| --- | ---: |
| load into DuckDB | 17,388.0 ms |
| full Parquet export | 3,718.7 ms |
| re-export, nothing changed | 20.9 ms |
| re-export, one partition changed | 26.3 ms |
| monthly average, all history - DuckDB table | 1.1 ms |
| monthly average, all history - Parquet | 15.6 ms |
| one source, latest month - DuckDB table | 0.7 ms |
| one source, latest month - Parquet | 6.9 ms |
| last 90 days as records - store.read() | 11.5 ms |
| last 90 days as records - read_parquet() | 43.7 ms |

An incremental export after one re-scored record rewrote 1 of 732 partitions.

## Reading the numbers

* **Parquet is for interchange, not for beating the store.** Queries against the native DuckDB table are faster than the same SQL over Parquet files (no file discovery or decoding); the export earns its place by being a third of the size of the JSON and readable by pandas, Spark and Athena without this package.
* **Incremental export cost tracks what changed**, not history: a re-scored record rewrites one partition, and the no-change case only compares the ledger with per-partition counts.
* **Partitioning by source and month yields many small files** (a few KiB each here). That keeps rewrites tiny but is the wrong shape for object stores with per-request cost; partitioning by year would cut the file count about twelvefold at the price of rewriting a year per change.
* **Loading dominates**: the row-by-row upsert in `HealthStore.load` is by far the slowest step. A bulk path (Arrow / appender into the staging table) is the obvious next optimisation.
