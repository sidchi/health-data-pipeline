# ADR 0003: Use DuckDB, not SQLite, for local history

## Status

Accepted. Recorded on 2027-01-02, after the code was written.

## Context

The Drive exports are rolling windows, so long-term history needs a store. It holds one person's
data, is written by a scheduled job or by hand, and is read for trends: aggregates over months of
daily rows. It should need no server, and the history should be portable to other tools.

## Decision

Keep history in a single DuckDB file (`health_pipeline/store.py`), with numbered append-only
migrations and hash-based upserts. Export it to partitioned Parquet for other tools
(`health_pipeline/parquet.py`). The Cloud Function does not use the store.

## Consequences

* Analytical SQL and Parquet reading and writing come with one dependency.
* One process can write a database file at a time. Fine for a cron job, wrong for a multi-user
  service.
* `TIMESTAMPTZ` does not keep the wearer's offset, so instants are a UTC column plus an offset
  column ([ADR 0002](0002-wake-day-attribution.md)).
* Row-by-row upserts are the slowest step: [the benchmark](../benchmarks.md) measures about 17 s to
  load 21,480 records, against milliseconds for the aggregate queries. A bulk staging path is the
  known improvement.
* DuckDB is a compiled dependency, imported only by the code paths that need it.

## Alternatives considered

* **SQLite.** Ships with Python and suits small transactional writes, which is where this store is
  weakest. It is row-oriented and needs a second library for Parquet. It was not benchmarked here,
  so this decision rests on the shape of the workload, not on a measured comparison.
* **Postgres.** A server to run, secure and back up for one person's data.
* **Parquet or JSON files only.** No transactions or keys, so idempotent re-scoring of a night would
  have to be rebuilt by hand.

## Enforced by

* `tests/test_store.py::TestIdempotentLoads::test_a_rescored_record_is_updated_in_place`
* `tests/test_store.py::TestIdempotentLoads::test_a_failed_load_leaves_no_trace`
* `tests/test_store.py::TestMigrations::test_ddl_matches_the_dataclasses`
* `tests/test_store.py::TestRoundTrip::test_local_offset_survives_storage`
* `tests/test_parquet.py::TestLayout::test_files_are_readable_without_this_package`
