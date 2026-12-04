# Roadmap — health-data-pipeline

WHOOP data exporter (local script + Google Cloud Function) that pulls recovery, sleep and strain data and writes daily summaries to Google Drive; grows into a multi-source pipeline with dashboards. The public repo uses SAMPLE data only. Never commit personal health data, tokens, or exports. Each item is one PR. The daily pipeline takes the first unchecked item.

- [x] 1. Hardening: move the hardcoded GDRIVE_FOLDER_ID (main.py, whoop.py) and other deployment-specific values into config/env, deduplicate shared logic between main.py and whoop.py into a package, add README (setup, WHOOP OAuth, Cloud Function deploy), ruff, pytest, GitHub Actions CI
- [x] 2. Tests: unit tests for token refresh, pagination and daily aggregation using recorded/synthetic WHOOP API fixtures (responses mocked)
- [x] 3. Sample-data generator producing realistic synthetic WHOOP-shaped sleep, recovery and strain data
- [x] 4. Unified schema + additional sources: normalize WHOOP, Apple Health export XML and Oura into one model, pluggable connectors with fixture tests
- [x] 5. Storage: DuckDB with incremental, idempotent loads alongside the Drive output
- [x] 6. Infra as code: Terraform for the Cloud Function, Cloud Scheduler and Secret Manager; deploy workflow
- [x] 7. Dashboard: React + Recharts views for recovery, sleep and strain trends, reading sample data
- [x] 8. Insights: weekly summary job (rolling averages, anomaly flags), optional LLM narrative
- [x] 9. Docker Compose for one-command local run with sample data
- [x] 10. Polish: screenshots, architecture diagram, demo deploy on sample data, v1.0 release

## Phase 2

Deeper correctness, resilience and operability on top of v1.0. Same rules: sample data only, one item per PR.

- [x] 1. Data-quality checks: plausibility bands, inverted fields, overlapping sleeps (double-counted nights), sleep-stage consistency, coverage gaps and freshness; a `python -m health_pipeline.quality` gate with exit codes; `quality.json` published by every run
- [ ] 2. Cross-source reconciliation: a "best available" daily view that picks each metric from a configurable source priority with per-field provenance, and flags nights where WHOOP, Oura and Apple Health disagree beyond a tolerance
- [ ] 3. Timezone and DST correctness: travel across offsets, DST transitions and sleeps spanning them; Hypothesis property tests for wake-day attribution, durations and DuckDB round trips
- [ ] 4. Resilient WHOOP sync: honour 429 `Retry-After` and 5xx with jittered backoff, incremental fetch from a persisted high-water mark with an overlap window for re-scored records, resumable after a partial failure
- [ ] 5. WHOOP webhooks: an HTTP Cloud Function that verifies the webhook signature, de-duplicates deliveries and fetches only the changed record; Terraform wiring and replay tests
- [ ] 6. Schema evolution and Parquet: a SCHEMA_VERSION 2 migration path (JSON and DuckDB), partitioned Parquet export by source and month, and a benchmark on five years of synthetic data
- [ ] 7. Observability: structured JSON logs, run metrics (records loaded, quality errors, data age) as Cloud Monitoring log-based metrics, and Terraform alert policies for failed runs and stale data
- [ ] 8. Dashboard insight views: sleep vs. next-day recovery and strain vs. recovery scatter with lag selection, a date-range filter, and data-quality badges read from `quality.json`
- [ ] 9. Architecture decision records: per-source no-blending, wake-day attribution, DuckDB over SQLite, report-don't-drop data quality, template-first LLM narrative
