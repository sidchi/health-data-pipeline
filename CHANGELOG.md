# Changelog

All notable changes to this project. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). A release is cut by pushing a `vX.Y.Z` tag;
`tools/release.py` refuses the tag unless it matches the versions below.

## [Unreleased]

### Added

- **Architecture decision records** (Phase 2, item 9): `docs/adr/` records five decisions with their
  costs and known gaps; `tests/test_adr.py` fails when a record cites a test, file or link that no
  longer exists. Corrects the description of what `--narrative llm` sends: flagged readings with
  their dates and values go along with the weekly aggregates.
- **Data-quality checks** (Phase 2, item 1): `health_pipeline.quality` reports implausible values,
  inverted heart-rate fields, overlapping sleeps, inconsistent sleep stages, odd workout
  durations, coverage gaps and (with `--as-of`) stale or future-dated sources;
  `python -m health_pipeline.quality` gates on them (exit 1); `python -m health_pipeline.run`
  publishes `public/data/quality.json`.
- **Cross-source reconciliation** (Phase 2, item 2): `health_pipeline.reconcile` builds a
  best-available daily view that picks each metric from a configurable source priority (global,
  per metric or per group) with per-field provenance, keeps hypnogram fields from one source,
  excludes vendor-scale scores, and flags days where comparable metrics disagree beyond a
  tolerance; `python -m health_pipeline.reconcile` (Markdown or JSON, `--fail-on-disagreement`);
  `python -m health_pipeline.run` publishes `public/data/reconciled.json`.
- **Time zones and DST** (Phase 2, item 3): `docs/time.md` states the day-attribution rules for
  DST, travel and the date line; Hypothesis property tests (`tests/test_time_properties.py`) and
  named cases (`tests/test_timezones.py`) cover wake-day attribution, durations and JSON/DuckDB
  round trips; `python -m whoop_exporter.sample --timezone ZONE` generates data in an IANA zone
  whose offsets follow its DST rules.

- **Resilient WHOOP sync** (Phase 2, item 4): every API call retries 429 (honouring
  `Retry-After`), 5xx, connection errors and timeouts with capped full-jitter backoff
  (`whoop_exporter.retry`); `python whoop.py --state [FILE] [--overlap-days N]` fetches from a
  persisted per-collection high-water mark with an overlap for re-scored records and resumes an
  interrupted run from its checkpointed steps (`whoop_exporter.sync`).

- **WHOOP webhooks** (Phase 2, item 5): `whoop_webhook` Cloud Function verifies WHOOP's HMAC
  signature (constant time, replay window), de-duplicates deliveries with a Cloud Storage ledger
  (`whoop_exporter.ledger`, atomic via generation preconditions, leased so a crashed run is
  retried), fetches only the changed record and writes `WhoopRecord-<kind>-<id>.json` (a tombstone
  for deletions); opt-in Terraform (`enable_webhook`), `python -m tools.replay_webhook`, and replay
  tests.

- **Schema evolution and Parquet** (Phase 2, item 6): unified JSON is now `schema_version` 2
  (adds `units` and `counts`; v1 files still load) and the DuckDB store gains migration 2
  (`export_partitions` ledger); `python -m health_pipeline.upgrade` upgrades JSON files and stores
  with backups and `--dry-run`; `--parquet DIR` exports Hive-partitioned (`source=`/`month=`)
  Parquet incrementally and crash-safely, `health_pipeline.parquet.read_parquet` reads it back;
  `python -m tools.bench_parquet` benchmarks five years of synthetic data (`docs/benchmarks.md`).

- **Observability** (Phase 2, item 7): both Cloud Functions log JSON lines (Cloud Logging
  severity, trace correlation, tracebacks Error Reporting can group) and end every run with a
  `run_finished` event (outcome, duration, record counts, data age; failures carry the exception
  class only); `python -m health_pipeline.run` logs the same event with records loaded and
  data-quality counts and takes `--log-format json`. Terraform adds log-based metrics, alert
  policies for failed runs and stale data (`alert_email_addresses`, `failed_runs_alert_threshold`,
  `max_data_age_hours`) and opt-in pipeline metrics (`pipeline_job_logs`).

### Fixed

- A recovery request that fails with anything other than 404 now fails the run instead of being
  skipped as "no recovery yet".
- `SleepSession` and `Workout` freeze their instants to fixed UTC offsets. Given `zoneinfo`
  datetimes, a night across a DST change used to get a wall-clock duration (an hour off), and a
  workout in the repeated hour could be rejected as ending before it started.

### Changed

- Refreshing the WHOOP token re-reads the secret and retries once when the refresh is rejected
  and a sibling function has rotated the token meanwhile.
- The `quality` and `reconcile` CLIs share their input flags and loading through
  `health_pipeline.inputs`.
- **Dashboard insight views** (Phase 2, item 8): sleep-vs-recovery and strain-vs-recovery scatter
  plots with a selectable lag, custom From/To dates, and data-quality badges read from
  `quality.json`, which the demo site now publishes beside `daily.json`.

## [1.0.0] - 2026-12-02

First complete release: a WHOOP exporter that grew into a multi-source pipeline with storage,
infrastructure as code, a dashboard, weekly insights and a public demo, all on synthetic data.

### Added

- **Demo site and polish** (#10): a static demo site built from the synthetic sample and deployed
  to GitHub Pages on every push to `main` (`tools/build_demo_site.sh`, `tools/build_site.py`);
  HTML pages and an index for the weekly reports; a "Weekly insights" link in the dashboard;
  README screenshots (`tools/screenshots.py`); an architecture document with Mermaid diagrams;
  this changelog and a tag-driven release workflow.
- **Docker Compose** (#9): `docker compose up` runs sample → DuckDB → daily view → weekly
  insights and serves the dashboard on nginx; locked-down containers and an end-to-end smoke test
  in CI.
- **Weekly insights** (#8): robust median/MAD baselines, adverse-direction anomaly flags, a
  two-marker illness signal, and an optional LLM narrative with a grounding check.
- **Dashboard** (#7): React + Recharts views for recovery, HRV, resting heart rate, sleep stages
  and strain, with accessible legends and data tables.
- **Terraform** (#6): Cloud Function, Cloud Scheduler, Secret Manager and keyless GitHub Actions
  deploys through Workload Identity Federation; deterministic function packaging.
- **DuckDB storage** (#5): incremental, idempotent, transactional loads with numbered migrations
  and a `load_runs` audit table.
- **Unified schema** (#4): WHOOP, Apple Health and Oura connectors normalised into one model.
- **Synthetic data generator** (#3): a seeded physiological model with ground-truth illness
  episodes.
- **Fixture-backed tests** (#2): a fake WHOOP API with pagination and refresh-token rotation.
- **Hardening** (#1): configuration via environment, the shared `whoop_exporter` package, ruff,
  pytest and CI.

### Fixed

- Nap aggregation in the daily summary (#2).
- Workout order in the daily view now matches whether records come from a file or the store
  (#9).

[Unreleased]: https://github.com/sidchi/health-data-pipeline/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/sidchi/health-data-pipeline/releases/tag/v1.0.0
